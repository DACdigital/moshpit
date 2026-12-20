"""A builder that is started on a task that was sent back always gets the review findings.

Real app, real run manager, scripted agents. Every builder start goes through one prompt: the dispatcher, a manual
start, the start queue (also after a server stop) and a stalled restart. The findings are read from the review table
when the run starts, never kept in the queue.
"""

import json
import threading

import pytest

from tests.flow_env import GOOD_ADD, commit_in
from tests.waiting import hold_open

ONE_ITEM = {"milestones": [{"id": "M1", "name": "Core", "items": [
    {"id": "R-1", "title": "Add", "spec": "1. add works.",
     "tasks": [{"title": "Add", "owns": ["add.py"], "description": "a", "role": "backend-dev"}]}]}]}
BLOCKING = [{"severity": "blocking", "file": "add.py", "line": 1, "text": "handle negative numbers"}]
SCENARIOS = [{"id": "S1", "title": "Adds", "covers": [1], "given": "two numbers", "when": "the user adds them",
              "then": "the sum shows"}]


@pytest.fixture
def flow(build_api):
    client, f = build_api()
    with client:
        yield f


def builder_prompts(calls):
    async def backend(client, text, tools):
        calls.append(text)
        commit_in(client.options.cwd, {"add.py": GOOD_ADD + f"# round {len(calls)}\n"})
        await tools.done("implemented", [])
    return backend


def ready(f):
    ids = f.plan_and_approve_specs(ONE_ITEM)
    f.until(lambda: all(f.task(t)["status"] == "ready" for t in ids), "ready")
    return ids[0]


def write(f, query, *args):
    with f.c.app.state.flow.conn() as c:
        c.execute(query, args)
        c.commit()


def add_review(f, tid, verdict, findings, uid):
    write(f, "INSERT INTO review (project_id, uid, task_id, run_id, verdict, summary, findings, created_at)"
             " VALUES ('demo', ?, ?, NULL, ?, 'the summary', ?, strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))",
          uid, tid, verdict, json.dumps(findings))


def add_scenarios(f, item, text="Given x"):
    write(f, "INSERT INTO scenario_set (project_id, item_id, status, scenarios, path, updated_at)"
             " VALUES ('demo', ?, 'approved', ?, ?, '2026-01-01T00:00:00Z')",
          item, json.dumps(SCENARIOS), f".moshpit/scenarios/{item}.md")


def stalled_builder_task(f, calls):
    """A task in building that no run is working on (a dispatch that was lost, a server that was stopped)."""
    tid = ready(f)
    agent = f.sql("SELECT id FROM agent WHERE role_id = 'backend-dev' AND def_status = 'active'")[0]["id"]
    write(f, "UPDATE task SET status = 'building', agent_id = ? WHERE project_id = 'demo' AND id = ?", agent, tid)
    return tid


def start_by_hand(f, tid, calls, body=None):
    n = len(calls)
    agent = f.task(tid)["agent_id"]
    f.ok(f.post("/runs", {"agent_id": agent, "task_id": tid, **(body or {})}), 201)
    f.until(lambda: len(calls) == n + 1, "the builder was started")
    return calls[-1]


def test_a_busy_restart_after_a_send_back_is_queued_then_started_with_the_findings(flow):
    """The reviewer reports changes inside its own run, so the restart is refused as busy and queued. This row passes
    on main too: the queue that holds it was added before this change."""
    f, calls, reviews, release = flow, [], [], threading.Event()

    async def reviewer(client, text, tools):
        reviews.append(text)
        if len(reviews) == 1:
            await tools.review_report("changes", "fix it", BLOCKING)
            await hold_open(release)
        else:
            await tools.review_report("approve", "ok", [])

    f.script.on["backend-dev"] = builder_prompts(calls)
    f.script.on["reviewer"] = reviewer
    tid = ready(f)
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: [r["kind"] for r in f.sql("SELECT kind FROM start_queue")] == ["builder_restart"], "queued")
    release.set()
    f.until(lambda: len(calls) == 2, "the builder started again")
    assert calls[1].count("handle negative numbers") == 1  # the send-back text holds no findings: said once
    assert "The review of" in calls[1] and "asked for changes." in calls[1]
    f.until(lambda: f.sql("SELECT 1 FROM start_queue") == [], "the queue is empty")
    f.until(lambda: f.task(tid)["status"] == "review", "back in review")


def test_one_send_back_gives_one_builder_run(flow):
    f, calls, reviews, release = flow, [], [], threading.Event()

    async def reviewer(client, text, tools):
        reviews.append(text)
        if len(reviews) == 1:
            await tools.review_report("changes", "fix it", BLOCKING)
            await hold_open(release)
        else:
            await tools.review_report("approve", "ok", [])

    f.script.on["backend-dev"] = builder_prompts(calls)
    f.script.on["reviewer"] = reviewer
    tid = ready(f)
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: [r["kind"] for r in f.sql("SELECT kind FROM start_queue")] == ["builder_restart"], "queued")
    for _ in range(3):  # more drains than events: none may start a second run
        f.c.portal.call(f.c.app.state.flow.drain_start_queue)
    release.set()
    f.until(lambda: f.task(tid)["status"] == "review" and len(reviews) == 2, "second review")
    assert len(calls) == 2
    assert len(f.sql("SELECT 1 FROM run WHERE agent_id = ?", f.task(tid)["agent_id"])) == 2


def test_a_start_with_no_prompt_of_a_sent_back_task_carries_the_findings(flow):
    """The dispatcher, the assign button and a manual start pass no prompt: the manager builds it."""
    f, calls = flow, []
    tid = stalled_builder_task(f, calls)
    add_review(f, tid, "changes", BLOCKING, "r1")
    f.script.on["backend-dev"] = builder_prompts(calls)
    prompt = start_by_hand(f, tid, calls)
    assert "handle negative numbers" in prompt and "add.py" in prompt
    assert prompt.startswith(f"Task {tid}: ")


def test_a_manual_start_with_a_prompt_still_carries_the_findings(flow):
    f, calls = flow, []
    tid = stalled_builder_task(f, calls)
    add_review(f, tid, "changes", BLOCKING, "r1")
    f.script.on["backend-dev"] = builder_prompts(calls)
    prompt = start_by_hand(f, tid, calls, {"prompt": "please hurry"})
    assert "please hurry" in prompt and "handle negative numbers" in prompt


def test_the_findings_are_read_from_the_database_when_a_queued_start_runs(flow):
    """A queue row holds no findings, so a row left by a stopped server (or a stall restart) gets the rows that are
    in the review table now."""
    f, calls = flow, []
    tid = stalled_builder_task(f, calls)
    add_review(f, tid, "changes", BLOCKING, "r1")
    f.script.on["backend-dev"] = builder_prompts(calls)
    from moshpit.flow import start_queue
    with f.c.app.state.flow.conn() as c:
        start_queue.enqueue(c, "demo", tid, "builder_restart", "backend-dev",
                            {"agent_id": f.task(tid)["agent_id"], "prompt": f"Task {tid} was interrupted."})
        c.commit()
    f.c.portal.call(f.c.app.state.flow.drain_start_queue)
    f.until(lambda: len(calls) == 1, "the queued builder started")
    assert "was interrupted" in calls[0] and "handle negative numbers" in calls[0]


def test_a_task_with_no_review_gets_no_findings_section_but_its_scenarios(flow):
    f, calls = flow, []
    f.script.on["backend-dev"] = builder_prompts(calls)
    tid = ready(f)
    add_scenarios(f, f.task(tid)["item_id"])
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: calls, "the first build started")
    assert "from the last review" not in calls[0] and "git merge origin/main" not in calls[0]
    assert ".moshpit/scenarios/R-1.md" in calls[0] and "the user adds them" in calls[0]
    assert f.task(tid)["title"] in calls[0]


def test_findings_of_an_older_round_do_not_come_back_after_an_approve(flow):
    f, calls = flow, []
    tid = stalled_builder_task(f, calls)
    add_review(f, tid, "changes", BLOCKING, "r1")
    add_review(f, tid, "approve", [], "r2")
    f.script.on["backend-dev"] = builder_prompts(calls)
    prompt = start_by_hand(f, tid, calls)
    assert "from the last review" not in prompt and "handle negative numbers" not in prompt
    assert "git merge origin/main" in prompt  # the task was reviewed, so this is a later start


def test_a_sent_back_start_tells_the_builder_to_merge_main_first(flow):
    f, calls = flow, []
    tid = stalled_builder_task(f, calls)
    add_review(f, tid, "changes", BLOCKING, "r1")
    f.script.on["backend-dev"] = builder_prompts(calls)
    assert "git merge origin/main" in start_by_hand(f, tid, calls)


def test_the_findings_are_cut_by_severity_and_size(flow):
    f, calls = flow, []
    tid = stalled_builder_task(f, calls)
    many = [{"severity": "nit", "file": "a.py", "line": i, "text": f"nit number {i} " + "x" * 400} for i in range(40)]
    many.append({"severity": "blocking", "file": "b.py", "line": 1, "text": "the one that must stay"})
    add_review(f, tid, "changes", many, "r1")
    f.script.on["backend-dev"] = builder_prompts(calls)
    prompt = start_by_hand(f, tid, calls)
    assert "the one that must stay" in prompt
    assert len(prompt) < 12000
    assert "more findings were cut" in prompt


def test_a_long_scenario_text_is_cut_at_a_line_and_names_the_file(flow):
    f, calls = flow, []
    f.script.on["backend-dev"] = builder_prompts(calls)
    tid = ready(f)
    item = f.task(tid)["item_id"]
    big = [dict(SCENARIOS[0], id=f"S{i}", then="a long result " + "y" * 200) for i in range(60)]
    write(f, "INSERT INTO scenario_set (project_id, item_id, status, scenarios, path, updated_at)"
             " VALUES ('demo', ?, 'approved', ?, ?, '2026-01-01T00:00:00Z')",
          item, json.dumps(big), f".moshpit/scenarios/{item}.md")
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: calls, "the first build started")
    assert "(cut; read the file)" in calls[0] and len(calls[0]) < 6000
