"""Team findings: short facts a builder leaves on moshpit_done for later builders. Off unless switched on."""

import asyncio
import json

import pytest
from mcp import types

from moshpit.flow import team_findings
from moshpit.workers.mcp import build_server, build_tools
from tests.flow_env import GOOD_ADD, commit_in

GOOD = {"fact": "add() takes ints only", "checked": "ran check.py", "files": ["add.py"]}


@pytest.fixture
def flow(build_api):
    client, f = build_api()
    with client:
        yield f


def switch_on(f, value="true"):
    path = f.c.app.state.runs.data_dir / "integrations.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"demo:\n  team_findings:\n    enabled: {value}\n")


def rows(f):
    return f.sql("SELECT * FROM team_finding ORDER BY rowid")


def build(f, findings_per_round):
    """One task; each builder round calls done with the next findings. A review asks for changes between rounds."""
    replies, offered, rounds, total = [], [], list(findings_per_round), len(findings_per_round)

    async def backend(client, text, tools):
        schema = next(t for t in build_tools(tools, role_id="backend-dev") if t.name == "moshpit_done").input_schema
        offered.append("findings" in schema["properties"])
        commit_in(client.options.cwd, {"add.py": GOOD_ADD + f"# round {len(replies)}\n"})
        replies.append(await tools.done("implemented", [], rounds.pop(0)))

    async def reviewer(client, text, tools):
        if rounds:
            await tools.review_report("changes", "again", [{"severity": "blocking", "file": "add.py", "line": 1,
                                                            "text": "round two"}])
        else:
            await tools.review_report("approve", "ok", [])

    f.script.on["backend-dev"] = backend
    f.script.on["reviewer"] = reviewer
    tid = f.plan_and_approve_specs()[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: len(f.get(f"/tasks/{tid}/checks").json()["reviews"]) == total
            and f.task(tid)["status"] == "review", "reviewed")
    return tid, replies, offered


def done_through_the_server(tools, arguments):
    """Call moshpit_done as an agent does: the server checks the input against the schema first."""
    server = build_server(tools, False, "backend-dev")["instance"]
    params = types.CallToolRequestParams(name="moshpit_done", arguments=arguments)
    return server.request_handlers[types.CallToolRequest](types.CallToolRequest(method="tools/call", params=params))


@pytest.mark.parametrize("findings", [
    None, "add.py is nice", {}, ["a string"], [{"fact": "f", "files": ["add.py"]}], [{**GOOD, "files": "add.py"}],
    [{**GOOD, "files": [1]}], [{**GOOD, "fact": 1}],
])
def test_a_wrong_shape_never_refuses_the_done_call(flow, findings):
    switch_on(flow)

    async def backend(client, text, tools):
        commit_in(client.options.cwd, {"add.py": GOOD_ADD})
        await done_through_the_server(tools, {"summary": "implemented", "findings": findings})

    flow.script.on["backend-dev"] = backend
    tid = flow.plan_and_approve_specs()[0]
    flow.until(lambda: flow.task(tid)["status"] == "ready", "ready")
    flow.ok(flow.post("/build/dispatch"))
    flow.until(lambda: flow.task(tid)["status"] == "review", "review")
    assert rows(flow) == []


def test_off_by_default_keeps_nothing_and_offers_no_field(flow):
    _, replies, offered = build(flow, [[GOOD]])
    assert rows(flow) == [] and offered == [False]
    assert "finding" not in replies[0].lower()


@pytest.mark.parametrize("text", ["other: 2020-13-45", "[unclosed", "demo: {team_findings: yes}", "demo: {team_findings: {enabled: 'true'}}"])
def test_only_a_true_setting_in_a_readable_file_is_on(tmp_path, text):
    (tmp_path / "integrations.yaml").write_text(text)
    assert not team_findings.enabled(tmp_path, "demo", "backend-dev")


def test_a_role_that_does_not_build_has_no_findings(tmp_path):
    (tmp_path / "integrations.yaml").write_text("demo: {team_findings: {enabled: true}}")
    assert team_findings.enabled(tmp_path, "demo", "backend-dev")
    assert not team_findings.enabled(tmp_path, "demo", "reviewer")


def test_saved_replaced_by_the_next_list_and_stamped_at_merge(flow):
    switch_on(flow)
    second = {**GOOD, "fact": "add() is tested by check.py"}
    tid, replies, offered = build(flow, [[GOOD], [second]])
    assert offered == [True, True] and "refused" not in replies[0]
    old, new = rows(flow)
    assert (old["id"], old["state"], old["state_by"]) == ("F-1", "replaced", new["agent_id"])
    assert (new["id"], new["state"], new["task_id"], new["base_commit"]) == ("F-2", "active", tid, None)
    assert new["fact"] == second["fact"] and json.loads(new["files"]) == ["add.py"] and new["run_id"]
    a = flow.ok(flow.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    flow.ok(flow.decide(a["id"]))
    old, new = rows(flow)
    assert new["base_commit"] == flow.git("rev-parse", "main") and old["base_commit"] is None


def test_bad_findings_are_named_and_the_good_one_is_kept(flow):
    switch_on(flow)
    bad = ["add.py is nice", {**GOOD, "files": ["gone.py"]}, GOOD, GOOD]
    tid, replies, _ = build(flow, [bad])
    assert [r["id"] for r in rows(flow)] == ["F-1"] and flow.task(tid)["status"] == "review"
    for part in ("#1: not an object", "#2: gone.py", "#4: only 3"):
        assert part in replies[0]


@pytest.mark.parametrize("change", [
    {"fact": ""}, {"fact": None}, {"fact": "x" * 301}, {"checked": "x" * 151}, {"checked": "\u200b"}, {"files": []},
    {"files": "add.py"}, {"files": [1]}, {"files": ["add.py"] * 6}, {"files": ["../add.py"]}, {"files": ["."]},
    {"files": ["*.py"]}, {"files": [".moshpit"]},
    {"files": ["\ud800.py"]}, {"fact": "/a " * 100},
])
def test_refused_finding(flow, change):
    switch_on(flow)
    _, replies, _ = build(flow, [[{**GOOD, **change}]])
    assert rows(flow) == [] and "#1:" in replies[0] and "ready for review" in replies[0]


def test_text_is_cleaned_to_one_line_without_secrets(flow):
    switch_on(flow)
    key = "gh" + "p_" + "a1B2" * 9
    value = "hunter" + "2222"
    fact = f"one\ntwo\u202e\x07 \ud800{key[:6]}\u200b{key[6:]} end /home/someone/x.py DATABASE_PASSWORD={value}"
    build(flow, [[{**GOOD, "fact": fact, "files": ["./check.py", "add.py"]}]])
    (row,) = rows(flow)
    assert row["fact"].startswith("one two <secret> end ")
    assert key[:6] not in row["fact"] and "someone" not in row["fact"] and value not in row["fact"]
    assert json.loads(row["files"]) == ["check.py", "add.py"]


def test_something_that_is_not_a_list_changes_nothing(flow):
    switch_on(flow)
    _, replies, _ = build(flow, [[GOOD], "add.py is nice"])
    assert [r["state"] for r in rows(flow)] == ["active"] and "not a list" in replies[1]


def test_a_failing_save_does_not_block_the_report(flow):
    switch_on(flow)
    with flow.c.app.state.flow.conn() as c:
        c.execute("CREATE TRIGGER no_findings BEFORE INSERT ON team_finding BEGIN SELECT RAISE(ABORT, 'full'); END")
        c.commit()
    tid, replies, _ = build(flow, [[GOOD]])
    assert "were not saved" in replies[0] and flow.task(tid)["status"] == "review"


def test_a_failing_log_does_not_block_the_review(flow):
    switch_on(flow)
    with flow.c.app.state.flow.conn() as c:
        c.execute("CREATE TRIGGER no_findings BEFORE INSERT ON team_finding BEGIN SELECT RAISE(ABORT, 'full'); END")
        c.execute("CREATE TRIGGER no_log BEFORE INSERT ON run_event WHEN NEW.payload LIKE '%findings_not_saved%'"
                  " BEGIN SELECT RAISE(ABORT, 'full'); END")
        c.commit()
    tid, replies, _ = build(flow, [[GOOD]])
    assert "were not saved" in replies[0] and flow.task(tid)["status"] == "review"
