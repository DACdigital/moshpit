"""The run that writes a review: it reads text that agents wrote, so its only tool is the report."""

import asyncio
from importlib.resources import files

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

from moshpit.flow import advisor
from moshpit.gates.errors import GateError
from moshpit.runs.manager import RunError
from moshpit.sync import sync_project
from moshpit.workers.claude import ClaudeAdapter
from moshpit.workers.mcp import build_tools
from tests.fakes import FakeSDK
from tests.test_claude_adapter import collect, spec
from tests.test_po import PLAN2
from tests.test_worker_mcp import Recorder
from tests.tool_helpers import tool_names

REPORT = "mcp__moshpit__moshpit_review_write"
OTHER_TOOLS = [("Read", {"file_path": "README.md"}), ("Grep", {"pattern": "x"}), ("Glob", {"pattern": "*"}),
               ("Bash", {"command": "cat README.md"}), ("Write", {"file_path": "x", "content": "x"}),
               ("Edit", {"file_path": "README.md"}), ("WebFetch", {"url": "https://example.org"}),
               ("WebSearch", {"query": "x"}), ("Agent", {"prompt": "x"}), ("Skill", {"skill": "x"}),
               ("ToolSearch", {"query": "x"}), ("AskUserQuestion", {"questions": []}),
               ("ExitPlanMode", {"plan": "x"}), ("mcp__docs__search", {}), ("mcp__moshpit__moshpit_status", {}),
               ("mcp__moshpit__moshpit_done", {}), ("mcp__moshpit__moshpit_propose_prompt", {}),
               ("mcp__moshpit__moshpit_decide", {}), ("SomethingNew", {})]
# a role file that asks for everything must change nothing
WIDE = ("tools:\n  allow: [Read, Bash, Write, WebFetch, \"Bash(cat *)\"]\n  deny: []\nmcp_servers: [docs]\n")


@pytest.fixture
def build(build_api):
    client, f = build_api(auto_review=False)
    with client:
        yield f


def add_writer(f, tools: str | None = None):
    root = f.repo / ".moshpit"
    role = files("moshpit").joinpath("template", "appraiser", "roles", "appraiser.md").read_text()
    if tools:
        start, end = role.index("tools:\n"), role.index("budget:\n")
        role = role[:start] + tools + role[end:]
    (root / "roles" / "appraiser.md").write_text(role)
    (root / "agents" / "A-17.md").write_text("---\nid: A-17\nstage_name: Liner Notes\nrole: appraiser\n---\n")
    with f.c.app.state.flow.conn() as c:
        sync_project(c, f.repo)


def start_writer(f, script):
    f.script.on["appraiser"] = script
    mgr = f.c.app.state.flow.get_mgr()
    return f.c.portal.call(mgr.start_phase_run, "demo", "A-17", "Write the review.")["id"]


def ended(f, run_id):
    mgr = f.c.app.state.flow.get_mgr()
    return f.until(lambda: (s := mgr.get_run("demo", run_id)["status"]) != "running" and s, "the writer run ended")


@pytest.mark.parametrize("lead", [False, True])
def test_the_writer_is_offered_only_the_report_tool(lead):
    assert tool_names(lead, "appraiser") == ["moshpit_review_write"]
    assert [t.name for t in build_tools(Recorder(), lead, "appraiser")] == ["moshpit_review_write"]


def test_no_other_role_is_offered_the_report_tool():
    for lead, role in [(True, "lead"), *((False, r) for r in ("advisor", "reviewer", "backend-dev", None))]:
        assert "moshpit_review_write" not in tool_names(lead, role)
        assert "moshpit_review_write" not in [t.name for t in build_tools(Recorder(), lead, role)]


@pytest.mark.parametrize("tools", [None, WIDE], ids=["shipped", "widened"])
def test_the_writer_run_can_use_nothing_but_the_report_tool(build, tools):
    f = build
    add_writer(f, tools)
    seen: dict = {}

    async def script(client, text, run_tools):
        o = client.options
        hook = o.hooks["PreToolUse"][0].hooks[0]
        seen["options"] = (o.tools, o.allowed_tools, sorted(o.mcp_servers), o.strict_mcp_config)
        for name, tool_input in [*OTHER_TOOLS, (REPORT, {})]:
            said = await hook({"tool_name": name, "tool_input": tool_input}, None, None)
            gate = await asyncio.wait_for(client.call_tool_gate(name, tool_input), 30)
            seen[name] = (said.get("hookSpecificOutput", {}).get("permissionDecision"), type(gate))

    ended(f, start_writer(f, script))
    assert seen["options"] == ([], [REPORT], ["moshpit"], True)
    assert {name: seen[name] for name, _ in OTHER_TOOLS} == {
        name: ("deny", PermissionResultDeny) for name, _ in OTHER_TOOLS}
    assert seen[REPORT] == (None, PermissionResultAllow)


def test_the_writer_is_not_told_to_use_tools_it_does_not_have(build):
    f = build
    add_writer(f)
    seen = []

    async def script(client, text, run_tools):
        seen.append(client.options.system_prompt["append"])

    ended(f, start_writer(f, script))
    assert "You are the appraiser" in seen[0]
    for word in ("moshpit_status", "moshpit_ask", "moshpit_done", "Use Read", "grep"):
        assert word not in seen[0]


def test_a_limited_run_loads_no_other_server_even_if_one_is_handed_to_the_adapter(tmp_path):
    sdk = FakeSDK()
    adapter = ClaudeAdapter(sdk)

    async def go():
        handle = await adapter.start(spec(tmp_path, only_tools=(REPORT,), connectors=(), mcp_servers={"docs": {}},
                                          moshpit_server={"type": "sdk", "name": "moshpit"}))
        await collect(adapter, handle)
        await adapter.stop(handle)

    asyncio.run(go())
    options = sdk.clients[0].options
    assert sorted(options.mcp_servers) == ["moshpit"] and options.strict_mcp_config is True


@pytest.mark.parametrize("percentage", [1.0, 95.0], ids=["small context", "full context"])
def test_a_writer_that_ends_its_turn_without_a_report_ends_the_run(build, percentage):
    f = build
    f.sdk.contexts = [{"totalTokens": 1000 * int(percentage), "maxTokens": 100000, "percentage": percentage}]
    add_writer(f)

    async def script(client, text, run_tools):
        pass

    assert ended(f, start_writer(f, script)) == "finished"
    assert [text for role, text in f.script.calls if role == "appraiser"] == ["Write the review."]  # no nudge


def test_a_report_with_no_review_waiting_is_refused(build):
    f = build
    add_writer(f)
    seen = []

    async def script(client, text, run_tools):
        with pytest.raises(ValueError, match="no review is waiting"):
            await run_tools.review_write({"summary": "s"})
        seen.append("writer")

    ended(f, start_writer(f, script))

    async def other(client, text, run_tools):
        with pytest.raises(PermissionError):
            await run_tools.review_write({"summary": "s"})
        seen.append("advisor")

    f.script.on["advisor"] = other
    f.ok(f.post("/advisor", {}), 201)
    f.until(lambda: seen == ["writer", "advisor"], "both runs asked")


def test_the_writer_is_never_started_on_a_task(build):
    f = build
    add_writer(f)
    mgr = f.c.app.state.flow.get_mgr()
    with f.c.app.state.flow.conn() as c:
        c.execute("INSERT INTO task (project_id, id, uid, title, role_id, status, phase_id, branch, created_by,"
                  " created_at) VALUES ('demo', 'T-90', 'u90', 't', 'backend-dev', 'ready', 'build', 'task/t-90',"
                  " 'test', '2026-01-01')")
        c.commit()
    with pytest.raises(RunError) as e:
        f.c.portal.call(mgr.start_run, "demo", "A-17", "T-90")
    assert e.value.code == "REVIEW_WRITER_WITH_TASK"


def test_a_plan_cannot_give_the_writer_a_task(build):
    f = build
    add_writer(f)
    doc = {"milestones": [{**PLAN2["milestones"][0], "items": [{**PLAN2["milestones"][0]["items"][0], "tasks": [
        {**PLAN2["milestones"][0]["items"][0]["tasks"][0], "role": "appraiser"}]}]}]}
    seen = []

    async def planner(client, text, tools):
        if text.startswith("Build planning"):
            try:
                await tools.plan_write(doc)
            except GateError as e:
                seen.append(e.message)
            await tools.done("planned", [])

    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    said = f.until(lambda: seen, "the plan was refused")
    assert "role 'appraiser'" in said[0]


def test_the_writers_cost_is_not_build_spend(build):
    f = build
    add_writer(f)

    async def script(client, text, run_tools):
        pass

    ended(f, start_writer(f, script))  # the fake result message carries a cost
    with f.c.app.state.flow.conn() as c:
        assert c.execute("SELECT SUM(cost_estimate_usd_micro) FROM usage_record WHERE project_id = 'demo'"
                         " AND run_id LIKE 'A-17.%'").fetchone()[0] > 0
        assert advisor.spend(c, "demo")["used_usd"] == 0
