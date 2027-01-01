"""moshpit_done asks a builder for its report: the refusal, the count, the stuck gate and what is kept."""

import asyncio
import json
from importlib.resources import files

import pytest
from mcp import types

from moshpit.events import append_run_event
from moshpit.flow import evidence
from moshpit.loader import project_from_text
from moshpit.workers.mcp import build_server, build_tools
from tests.fakes import init_msg, result_msg, text_msg, tool_msg, tool_result_msg
from tests.flow_env import GOOD_ADD, commit_in, role_of, run_git, tools_of
from tests.test_task_evidence import NOT_RUN, RAN, call


@pytest.fixture
def flow(build_api):
    client, f = build_api(auto_review=False)  # no checks and no reviewer: only moshpit_done is under test
    with client:
        yield f


def switch_on(f):
    switch(f, "true")


def switch(f, value):
    path = f.repo / ".moshpit" / "project.yaml"
    path.write_text(path.read_text() + f"task_evidence: {value}\n")
    run_git(f.repo, "commit", "-q", "-am", "ask builders for evidence")


ASK = object()  # in a turn of `build`: ask a question and do not wait for the answer


def build(f, turns, files=None, before=()):
    """One task. Each entry of `turns` is what the builder sends as evidence in that call; the calls of one list
    happen in the same turn. `before` are messages the builder's model sends before its first call."""
    replies, offered, prompts, asked = [], [], [], []
    turns = list(turns)

    async def behavior(client, text):
        if role_of(client) != "backend-dev":
            async for m in f.script.behavior(client, text):
                yield m
            return
        yield init_msg()
        prompts.append(text)
        tools = tools_of(client)
        schema = next(t for t in build_tools(tools, role_id="backend-dev") if t.name == "moshpit_done").input_schema
        offered.append("evidence" in schema["properties"])
        if text.startswith("Task"):
            commit_in(client.options.cwd, files or {"add.py": GOOD_ADD})
            for m in before:
                yield m
        if turns:
            for sent in turns.pop(0):
                if sent is ASK:  # the question stays open while the turn goes on and ends
                    asked.append(asyncio.create_task(tools.ask(
                        "Which colour?", ["red", "blue"], "red", "legal", why="The colour decides the label.",
                        option_effects=["red: ship the red label.", "blue: ship the blue label."])))
                    while not f.sql("SELECT 1 FROM approval WHERE gate IN ('question', 'stuck')"):
                        await asyncio.sleep(0.01)
                else:
                    replies.append(await tools.done("implemented", [], None, sent))
        yield text_msg("turn over")
        yield result_msg()

    tid = f.plan_and_approve_specs()[0]
    f.sdk.behavior = behavior
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    return tid, replies, offered, prompts


def done_events(f):
    return [p for r in f.sql("SELECT payload FROM run_event WHERE kind = 'system' ORDER BY rowid")
            if (p := json.loads(r["payload"])).get("event") == "done" and p["summary"] == "implemented"]


def test_the_report_is_kept_on_the_done_entry_and_matches_the_log(flow):
    switch_on(flow)
    ran = (tool_msg("Bash", {"command": "python3 check.py"}), tool_result_msg(content="checks passed"))
    tid, _, offered, _ = build(flow, [[{"scenarios": [RAN]}]], before=ran)
    flow.until(lambda: flow.task(tid)["status"] == "review", "review")
    report = done_events(flow)[0]["evidence"]
    assert offered[0] is True and report["scenarios"][0]["title"] == "adds"
    with flow.c.app.state.flow.conn() as c:
        got = evidence.checked(evidence.task_log(c, "demo", tid), report, flow.task(tid)["worktree_path"])[0]
    assert got["marks"] == [] and got["output"] == "checks passed"


def test_a_project_that_says_nothing_is_asked(task_evidence_default, flow):
    tid, replies, offered, _ = build(flow, [[None, {"scenarios": [NOT_RUN]}]])
    flow.until(lambda: flow.task(tid)["status"] == "review", "review")
    assert offered == [True] and replies[0].startswith("Refused: no evidence")


def test_false_in_project_yaml_asks_for_nothing(task_evidence_default, flow):
    switch(flow, "false")
    tid, replies, offered, _ = build(flow, [[None]])
    flow.until(lambda: flow.task(tid)["status"] == "review", "review")
    assert offered == [False] and replies[0].startswith("ok.")
    assert "evidence" not in done_events(flow)[0]


def test_a_refused_call_leaves_the_task_in_building_and_the_next_one_passes(flow):
    switch_on(flow)
    tid, replies, _, _ = build(flow, [[None, {"no_runtime_change": "docs"}, {"scenarios": [NOT_RUN]}]])
    flow.until(lambda: flow.task(tid)["status"] == "review", "review")
    assert [r.startswith("Refused") for r in replies] == [True, True, False]
    assert len(done_events(flow)) == 1 and flow.approvals("stuck") == []


def test_a_text_only_change_needs_only_the_reason(flow):
    switch_on(flow)
    tid, replies, _, _ = build(flow, [[{"no_runtime_change": "only the readme"}]], files={"README.md": "# Demo\n"})
    flow.until(lambda: flow.task(tid)["status"] == "review", "review")
    assert replies[0].startswith("ok.")


def test_the_third_refusal_asks_the_stuck_gate_and_an_allow_lets_the_builder_go_on(flow):
    switch_on(flow)
    tid, replies, _, prompts = build(flow, [[None, None, None], [None, {"scenarios": [NOT_RUN]}]])
    gate = flow.until(lambda: flow.approvals("stuck"), "stuck gate")[0]
    assert "no evidence after 3 tries" in json.dumps(gate) and flow.task(tid)["status"] == "building"
    assert "End your turn" in replies[2] and "End your turn" not in replies[1]
    flow.ok(flow.decide(gate["id"], note="report not_run and say why"))
    flow.until(lambda: flow.task(tid)["status"] == "review", "review")
    assert "report not_run and say why" in prompts[-1]
    assert "End your turn" not in replies[3]  # the count started again with the gate


def test_a_denied_gate_stops_the_run(flow):
    switch_on(flow)
    tid, _, _, _ = build(flow, [[None, None, None]])
    gate = flow.until(lambda: flow.approvals("stuck"), "stuck gate")[0]
    flow.ok(flow.decide(gate["id"], "reject", note="no"))
    flow.until(lambda: flow.sql("SELECT 1 FROM run WHERE task_id = ? AND status = 'interrupted'", tid), "run stopped")
    assert flow.task(tid)["status"] != "review" and done_events(flow) == []


def test_a_command_only_the_reviewer_ran_is_not_found(flow):
    tid = flow.plan_and_approve_specs()[0]
    with flow.c.app.state.flow.conn() as c:
        c.execute("INSERT INTO agent (project_id, id, uid, role_id, stage_name, def_status, created_by, created_at)"
                  " VALUES ('demo', 'A-90', 'u-a90', 'reviewer', 'R', 'active', 'moshpit', '2026-01-01')")
        c.execute("INSERT INTO run (project_id, id, uid, agent_id, task_id, mode, started_at, created_at)"
                  " VALUES ('demo', 'A-90.1', 'u-r90', 'A-90', ?, 'plan', '2026-01-01', '2026-01-01')", (tid,))
        for kind, payload in call("python3 check.py"):
            append_run_event(c, None, "demo", "A-90.1", kind, payload)
        got = evidence.checked(evidence.task_log(c, "demo", tid), evidence.report({"scenarios": [RAN]}), "")[0]
    assert got["marks"] == ["not found in the log"]


@pytest.mark.parametrize("sent", ["I tested it", {"scenarios": "all"}, {"scenarios": [{"command": 1}]}, 7],
                         ids=["words", "not-a-list", "number-as-command", "number"])
def test_a_wrong_shape_reaches_moshpits_own_refusal(flow, sent):
    switch_on(flow)
    answers = []

    async def backend(client, text, tools):
        if text.startswith("Task"):
            commit_in(client.options.cwd, {"add.py": GOOD_ADD})
            handler = build_server(tools, False, "backend-dev")["instance"].get_request_handler("tools/call").handler
            out = await handler(None, types.CallToolRequestParams(
                name="moshpit_done", arguments={"summary": "implemented", "evidence": sent}))
            answers.append(out.content[0].text)

    flow.script.on["backend-dev"] = backend
    tid = flow.plan_and_approve_specs()[0]
    flow.until(lambda: flow.task(tid)["status"] == "ready", "ready")
    flow.ok(flow.post("/build/dispatch"))
    assert flow.until(lambda: answers, "answer")[0].startswith("Refused: no evidence")


def test_project_yaml_takes_the_switch():
    text = "id: demo\nname: Demo\ntask_evidence: false\nphases: [{id: build, name: Build, roles: []}]\n"
    assert project_from_text(text).task_evidence is False


def test_a_diff_that_cannot_be_read_refuses_nobody(flow):
    switch_on(flow)
    replies = []

    async def backend(client, text, tools):
        if text.startswith("Task"):
            commit_in(client.options.cwd, {"add.py": GOOD_ADD})
            with flow.c.app.state.flow.conn() as c:
                c.execute("UPDATE project SET main_branch = 'gone' WHERE id = 'demo'")
                c.commit()
            replies.append(await tools.done("implemented", [], None, {"no_runtime_change": "only words"}))

    flow.script.on["backend-dev"] = backend
    tid = flow.plan_and_approve_specs()[0]
    flow.until(lambda: flow.task(tid)["status"] == "ready", "ready")
    flow.ok(flow.post("/build/dispatch"))
    assert flow.until(lambda: replies, "answer")[0].startswith("ok.")
    assert flow.sql("SELECT 1 FROM run_event WHERE payload LIKE '%evidence_diff_not_read%'")


def test_one_refusal_and_an_ended_turn_get_the_usual_reminder_and_no_gate(flow):
    switch_on(flow)
    flow.c.app.state.runs.idle_nudge = True  # the test server starts with nudges off
    tid, _, _, prompts = build(flow, [[None], [{"scenarios": [NOT_RUN]}]])
    flow.until(lambda: flow.task(tid)["status"] == "review", "review")
    assert "without calling moshpit_done" in prompts[1] and flow.approvals("stuck") == []


def test_an_ended_turn_does_not_count_as_a_refusal(flow):
    switch_on(flow)
    flow.c.app.state.runs.idle_nudge = True  # the test server starts with nudges off
    tid, replies, _, _ = build(flow, [[], [None, None, {"scenarios": [NOT_RUN]}]])
    flow.until(lambda: flow.task(tid)["status"] == "review", "review")
    assert "End your turn" not in replies[1] and flow.approvals("stuck") == []


def test_no_stuck_gate_while_a_question_of_the_run_is_open(flow):
    switch_on(flow)
    build(flow, [[ASK, None, None, None]])
    flow.until(lambda: flow.sql("SELECT 1 FROM agent WHERE role_id = 'backend-dev' AND step = 'idle'"), "the turn ended")
    assert flow.sql("SELECT 1 FROM approval WHERE payload LIKE '%no evidence after 3 tries%'") == []


def test_the_tool_names_the_three_results(flow):
    switch_on(flow)
    named = []

    async def backend(client, text, tools):
        if text.startswith("Task"):
            schema = next(t for t in build_tools(tools, role_id="backend-dev") if t.name == "moshpit_done").input_schema
            form = schema["properties"]["evidence"]["anyOf"][0]
            named.append(form["properties"]["scenarios"]["items"]["properties"]["result"].get("enum"))

    flow.script.on["backend-dev"] = backend
    tid = flow.plan_and_approve_specs()[0]
    flow.until(lambda: flow.task(tid)["status"] == "ready", "ready")
    flow.ok(flow.post("/build/dispatch"))
    assert flow.until(lambda: named, "the builder started")[0] == ["pass", "fail", "not_run"]


def test_only_a_builder_on_a_task_is_asked(build_api):
    client, f = build_api()  # with checks and the reviewer, who runs on the builder's task
    offered = {}
    with client:
        switch_on(f)

        async def behavior(client_, text):
            tools = tools_of(client_)
            done = next(t for t in build_tools(tools) if t.name == "moshpit_done")
            offered[role_of(client_)] = "evidence" in done.input_schema["properties"]
            if role_of(client_) == "reviewer":
                yield init_msg()
                await tools.review_report("approve", "ok", [])
                yield result_msg()
                return
            async for m in f.script.behavior(client_, text):
                yield m

        async def backend(client_, text, tools):
            if text.startswith("Task"):
                commit_in(client_.options.cwd, {"add.py": GOOD_ADD})
                await tools.done("implemented", [], None, {"scenarios": [NOT_RUN]})

        f.script.on["backend-dev"] = backend
        f.sdk.behavior = behavior
        tid = f.plan_and_approve_specs()[0]
        f.until(lambda: f.task(tid)["status"] == "ready", "ready")
        f.ok(f.post("/build/dispatch"))
        f.until(lambda: "reviewer" in offered, "the reviewer started", 60)
    assert {role: offered[role] for role in ("planner", "backend-dev", "reviewer")} == {
        "planner": False, "backend-dev": True, "reviewer": False}


def test_the_builder_can_name_the_pages_it_changed(flow):
    switch_on(flow)
    said = []

    async def backend(client, text, tools):
        if text.startswith("Task"):
            done = next(t for t in build_tools(tools, role_id="backend-dev") if t.name == "moshpit_done")
            said.append((done.description, done.input_schema["properties"]["evidence"]["anyOf"][0]["properties"]))

    flow.script.on["backend-dev"] = backend
    tid = flow.plan_and_approve_specs()[0]
    flow.until(lambda: flow.task(tid)["status"] == "ready", "ready")
    flow.ok(flow.post("/build/dispatch"))
    text, form = flow.until(lambda: said, "the builder started")[0]
    assert form["pages"] == {"type": "array", "items": {"type": "string"}} and "evidence.pages" in text


def test_page_entries_are_read_until_five_are_kept_and_no_further():
    class Pages(list):
        def __iter__(self):
            yield from (f"/{n}" for n in range(5))
            raise AssertionError("read past the fifth page")

    said = evidence.report({"scenarios": [NOT_RUN], "pages": Pages()})
    assert said["pages"] == [f"/{n}" for n in range(5)]


ROLES = files("moshpit").joinpath("template", "default", "roles")


@pytest.mark.parametrize("role", ["agentic-engineer", "backend-dev", "devops", "docs-writer", "frontend-dev",
                                  "test-agent"])
def test_a_builder_role_names_the_evidence_argument(role):
    assert "`evidence` argument of moshpit_done" in ROLES.joinpath(f"{role}.md").read_text()


def test_the_reviewer_no_longer_waits_to_be_given_a_report():
    text = ROLES.joinpath("reviewer.md").read_text()
    assert "If you are given" not in text and "your first message" in text
    assert "Only backend-dev, frontend-dev and qa are asked for a \"Self-check\"" in text
