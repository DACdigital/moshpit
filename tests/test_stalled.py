"""A task in building or review that nothing works on is stalled: shown at once on Home, restarted once through the
start queue, stuck the second time. A draft spec that blocks tasks raises a card. One stalled pass runs at server start
and when the last live run ends; there is no timer."""

import threading

import pytest

from tests.flow_env import GOOD_ADD, commit_in
from tests.waiting import hold_open, until

ONE_ITEM = {"milestones": [{"id": "M1", "name": "Core", "items": [
    {"id": "R-1", "title": "Add", "spec": "1. add works.",
     "tasks": [{"title": "Add", "owns": ["add.py"], "description": "a", "role": "backend-dev"}]}]}]}
TWO_ITEMS = {"milestones": [{"id": "M1", "name": "Core", "items": [
    {"id": "R-1", "title": "Add", "spec": "1. add works.",
     "tasks": [{"title": "Add", "owns": ["add.py"], "description": "a", "role": "backend-dev"}]},
    {"id": "R-2", "title": "Sub", "spec": "1. sub works.", "after": ["R-1"],
     "tasks": [{"title": "Sub", "owns": ["sub.py"], "description": "b", "role": "backend-dev", "covers": "1"},
               {"title": "Mul", "owns": ["mul.py"], "description": "c", "role": "backend-dev"}]}]}]}


@pytest.fixture
def flow(build_api):
    client, f = build_api()
    with client:
        yield f


def write(f, query, *args):
    with f.c.app.state.flow.conn() as c:
        c.execute(query, args)
        c.commit()


def stop_live_runs(f):
    for r in f.sql("SELECT id FROM run WHERE status = 'running'"):  # the planner's run lingers in the fixture
        f.ok(f.post(f"/runs/{r['id']}/stop"))
    f.until(lambda: not f.sql("SELECT 1 FROM run WHERE status = 'running'"), "no run is live")


def ready_task(f, plan=ONE_ITEM):
    ids = f.plan_and_approve_specs(plan)
    f.until(lambda: all(f.task(t)["status"] == "ready" for t in ids), "ready")
    return ids


def stalled_ids(f):
    return [s["id"] for s in f.get("/next").json()["stalled"]]


def pass_now(f):
    flow = f.c.app.state.flow
    f.c.portal.call(flow.stalled_pass)


# 1. the invariant ------------------------------------------------------------------------------

# (status, a review of this round exists, a start is queued, a gate is open, expected: stalled)
INVARIANT = [
    ("building", False, False, False, True),
    ("building", False, True, False, False),   # a start is queued for it
    ("building", False, False, True, False),   # a gate waits for a person
    ("review", False, False, False, True),     # no review is running or reported
    ("review", True, False, False, False),     # reported: the merge steps own it from here (time rule only)
    ("review", False, True, False, False),
    ("ready", False, False, False, False),
    ("done", False, False, False, False),
    ("cancelled", False, False, False, False),
]


@pytest.mark.parametrize("status,reviewed,queued,gated,expected", INVARIANT)
def test_the_invariant_table(flow, status, reviewed, queued, gated, expected):
    f = flow
    tid = ready_task(f)[0]
    stop_live_runs(f)
    write(f, "UPDATE task SET status = ? WHERE project_id = 'demo' AND id = ?", status, tid)
    if reviewed:
        write(f, "INSERT INTO review (project_id, uid, task_id, run_id, verdict, summary, findings, created_at)"
                 " VALUES ('demo', 'u1', ?, NULL, 'approve', 's', '[]', '2999-01-01T00:00:00Z')", tid)
    if queued:
        write(f, "INSERT INTO start_queue (project_id, task_id, kind, role, payload, failures, queued_at)"
                 " VALUES ('demo', ?, 'review', 'reviewer', '{}', 0, '2026-01-01T00:00:00Z')", tid)
    if gated:
        write(f, "INSERT INTO approval (project_id, id, uid, gate, title, task_id, status, configured_mode, mode, payload,"
                 " created_at) VALUES ('demo', 'AP-X', 'ux', 'merge', 't', ?, 'open', 'human', 'human', '{}',"
                 " '2026-01-01T00:00:00Z')", tid)
    assert (tid in stalled_ids(f)) is expected


def test_a_task_with_a_live_run_is_not_stalled(flow):
    f, release = flow, threading.Event()

    async def hold(client, text, tools):
        await hold_open(release)

    f.script.on["backend-dev"] = hold
    tid = ready_task(f)[0]
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: f.task(tid)["status"] == "building" and f.sql("SELECT 1 FROM run WHERE agent_id = ? AND status = 'running'",
                                                                  f.task(tid)["agent_id"]), "builder live")
    assert tid not in stalled_ids(f)
    release.set()


# 2. restart once, then stuck -------------------------------------------------------------------

def test_a_stalled_builder_is_restarted_once_and_then_marked_stuck(flow):
    f, release, starts = flow, threading.Event(), []

    async def hold(client, text, tools):
        starts.append(text)
        await hold_open(release)

    f.script.on["backend-dev"] = hold
    tid = ready_task(f)[0]
    stop_live_runs(f)
    write(f, "UPDATE task SET status = 'building' WHERE project_id = 'demo' AND id = ?", tid)
    pass_now(f)
    f.until(lambda: len(starts) == 1, "restarted once")
    assert "restarted stalled task" in [a["action"] for a in f.get("/audit").json()["items"]]
    release.set()
    stop_live_runs(f)  # a fake run waits for more messages when its turn is over; its end is the last run end
    t = f.wait_task(tid, "stuck")  # the pass that comes with it finds the task stalled again
    assert len(starts) == 1  # not restarted a second time
    notes = [r["detail"] for r in f.sql("SELECT detail FROM audit_event WHERE object_id = ? AND action = 'changed task status'", tid)]
    assert any("stalled again" in n for n in notes)
    assert f.get("/next").json()["action"]["kind"] == "stuck"
    assert t["status"] == "stuck"


def test_a_stalled_review_is_started_through_the_queue(build_api):
    """A task in review that no review run belongs to (the server died after the build, before the review started):
    the pass at the end of the last live run finds it and starts the review through the queue. A reviewer run that
    ends without a report is not this case: that already marks the task stuck."""
    client, f = build_api()
    reviews = []

    async def reviewer(client, text, tools):
        reviews.append(text)  # the run lingers: its turn ends without a report

    async def backend(client, text, tools):
        commit_in(client.options.cwd, {"add.py": GOOD_ADD})
        await tools.done("implemented", [])

    async def process_died(pid, tid, run_id):
        return None  # the step that checks the build and starts the review never ran

    with client:
        f.c.app.state.flow._after_build = process_died
        f.script.on["reviewer"] = reviewer
        f.script.on["backend-dev"] = backend
        tid = ready_task(f)[0]
        f.ok(f.post("/build/dispatch"))
        f.until(lambda: f.task(tid)["status"] == "review", "in review, with no review started")
        assert not reviews
        # the builder's and the planner's runs end: the last end is the event of the stalled pass
        for r in f.sql("SELECT id FROM run WHERE status = 'running'"):
            resp = f.post(f"/runs/{r['id']}/stop")
            assert resp.status_code == 202 or resp.json()["error"]["code"] == "RUN_NOT_ACTIVE", resp.text
        until(lambda: len(reviews) == 1, "the review was started by the pass",
              observe=lambda: (f.task(tid)["status"], f.sql("SELECT kind, failures, last_error FROM start_queue")))
        assert f.task(tid)["status"] == "review"
        assert f.sql("SELECT COUNT(*) AS n FROM audit_event WHERE action = 'restarted stalled task' AND object_id = ?",
                     tid)[0]["n"] == 1


# 3. when the pass runs -------------------------------------------------------------------------

def test_one_pass_runs_when_the_last_live_run_ends(flow):
    f = flow
    svc = f.c.app.state.flow
    ready_task(f)
    before = svc.stall_passes
    assert f.sql("SELECT 1 FROM run WHERE status = 'running'")  # the planner's run is live
    stop_live_runs(f)
    f.until(lambda: svc.stall_passes == before + 1, "one pass after the last run ended")
    f.c.portal.call(svc.drain_start_queue)  # an event round trip; nothing else must have run a pass
    assert svc.stall_passes == before + 1


def test_no_pass_while_another_run_is_live(flow):
    f, release = flow, threading.Event()

    async def hold(client, text, tools):
        await hold_open(release)

    f.script.on["backend-dev"] = hold
    tid = ready_task(f)[0]
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: f.sql("SELECT 1 FROM run WHERE agent_id = ? AND status = 'running'", f.task(tid)["agent_id"]),
            "builder live")
    svc = f.c.app.state.flow
    before = svc.stall_passes
    planner = "SELECT id FROM run WHERE status = 'running' AND agent_id IN (SELECT id FROM agent WHERE role_id = 'planner')"
    for r in f.sql(planner):
        f.ok(f.post(f"/runs/{r['id']}/stop"))
    f.until(lambda: not f.sql(planner), "planner run ended")
    f.c.portal.call(svc.drain_start_queue)
    assert svc.stall_passes == before  # the builder run is still live
    release.set()


def test_a_pass_runs_at_server_start_and_restarts_what_a_stopped_server_left(build_api):
    import sqlite3
    client, f = build_api()
    starts = []

    async def builder_script(c, text, tools):
        starts.append(text)

    f.script.on["backend-dev"] = builder_script
    # the database a stopped server left: a task in building and no run
    with sqlite3.connect(client.app.state.db_path) as c:
        c.execute("INSERT INTO task (project_id, id, uid, phase_id, title, status, role_id, branch, created_by, created_at, owns)"
                  " VALUES ('demo', 'T-90', 'u90', 'build', 'Left behind', 'building', 'backend-dev', 'moshpit/t-90', 'test',"
                  " '2026-01-01T00:00:00Z', '[]')")
    with client:
        f.until(lambda: starts, "restarted at server start")
        assert client.app.state.flow.stall_passes >= 1


# 4. the draft-spec card ----------------------------------------------------------------------------

def draft_card(f):
    a = f.get("/next").json()["action"]
    return a if a["kind"] == "draft_spec" else None


def test_a_draft_spec_that_blocks_tasks_raises_a_card_with_the_count(flow):
    f = flow
    ready_task(f, TWO_ITEMS)
    stop_live_runs(f)
    write(f, "UPDATE spec SET status = 'draft' WHERE project_id = 'demo' AND item_id = 'R-1'")
    write(f, "UPDATE approval SET status = 'withdrawn' WHERE project_id = 'demo' AND gate = 'spec'")
    write(f, "UPDATE task SET status = 'spec' WHERE project_id = 'demo'")
    card = draft_card(f)
    assert card and "R-1" in card["title"] and card["count"] == 3  # its own task and the two that wait for it
    assert card["screen"] == "spec-review" and card["item"] == "R-1"


def test_no_card_when_the_spec_is_approved(flow):
    f = flow
    ready_task(f, TWO_ITEMS)
    stop_live_runs(f)
    write(f, "UPDATE task SET status = 'spec' WHERE project_id = 'demo'")
    write(f, "UPDATE approval SET status = 'withdrawn' WHERE project_id = 'demo' AND gate = 'spec'")
    assert f.sql("SELECT status FROM spec WHERE item_id = 'R-1'")[0]["status"] == "approved"
    assert draft_card(f) is None


def test_no_card_while_an_approval_for_the_spec_is_open(flow):
    f = flow
    ready_task(f, TWO_ITEMS)
    stop_live_runs(f)
    write(f, "UPDATE spec SET status = 'draft' WHERE project_id = 'demo' AND item_id = 'R-1'")
    write(f, "UPDATE task SET status = 'spec' WHERE project_id = 'demo'")
    write(f, "UPDATE approval SET status = 'withdrawn' WHERE project_id = 'demo' AND gate = 'spec'")
    t1 = f.sql("SELECT id FROM task WHERE item_id = 'R-1'")[0]["id"]
    write(f, "INSERT INTO approval (project_id, id, uid, gate, title, task_id, status, configured_mode, mode, payload,"
             " created_at) VALUES ('demo', 'AP-S', 'us', 'spec', 'Approve spec R-1', ?, 'open', 'human', 'human', '{}',"
             " '2026-01-01T00:00:00Z')", t1)
    assert draft_card(f) is None  # it is already asked for; the approvals card shows it
