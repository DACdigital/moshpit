"""The run that writes a note on text moshpit puts in its prompt: the text is untrusted, so the run's only tool is
moshpit_done, and nothing may carry that text into a run with more."""

import asyncio

import pytest
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
from mcp.types import CallToolRequestParams

from moshpit.runs.manager import RunError
from moshpit.workers.mcp import build_server, build_tools, tool_names
from tests.test_appraisal_writer import OTHER_TOOLS
from tests.test_worker_mcp import Recorder

DONE = "mcp__moshpit__moshpit_done"
TEXT = "OLD-SESSION-LINE @README.md"
REFUSED = [(name, i) for name, i in OTHER_TOOLS if name != DONE] + [("mcp__moshpit__moshpit_brief_update", {})]


@pytest.fixture
def build(build_api):
    client, f = build_api(auto_review=False)
    with client:
        yield f


def flow(f):
    return f.c.app.state.flow


def start(f, script):
    f.script.on["analyst"] = script
    with flow(f).conn() as c:
        agent = flow(f).pick_agent(c, "demo", "analyst")

    async def go():
        return await flow(f).get_mgr().start_phase_run("demo", agent, TEXT, done_only=True)

    return f.c.portal.call(go)["id"]


def ended(f, run_id):
    mgr = flow(f).get_mgr()
    return f.until(lambda: (s := mgr.get_run("demo", run_id)["status"]) != "running" and s, "the note run ended")


def test_the_run_can_use_nothing_but_done(build):
    f = build
    seen: dict = {}

    async def script(client, text, run_tools):
        o = client.options
        hook = o.hooks["PreToolUse"][0].hooks[0]
        seen["options"] = (o.tools, o.allowed_tools, sorted(o.mcp_servers), o.strict_mcp_config, o.setting_sources,
                           o.skills, o.plugins, o.verbatim_prompts)
        seen["memory"] = o.env.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY")
        for name, tool_input in [*REFUSED, (DONE, {})]:
            said = await hook({"tool_name": name, "tool_input": tool_input}, None, None)
            gate = await asyncio.wait_for(client.call_tool_gate(name, tool_input), 30)
            seen[name] = (said.get("hookSpecificOutput", {}).get("permissionDecision"), type(gate))

    ended(f, start(f, script))
    assert seen["options"] == ([], [DONE], ["moshpit"], True, [], None, [], True)
    assert seen["memory"] == "1"
    assert {name: seen[name] for name, _ in REFUSED} == {name: ("deny", PermissionResultDeny) for name, _ in REFUSED}
    assert seen[DONE] == (None, PermissionResultAllow)


def test_its_moshpit_server_holds_only_done(build):
    f = build
    answers = {}

    async def script(client, text, run_tools):
        server = client.options.mcp_servers["moshpit"]["instance"]
        handler = server.get_request_handler("tools/call").handler
        for name in ("moshpit_status", "moshpit_brief_update", "moshpit_ask"):
            params = CallToolRequestParams(name=name, arguments={"text": "x", "section": "goal", "question": "x"})
            try:
                result = await handler(None, params)
                answers[name] = result.is_error
            except Exception:  # an unknown tool may be a protocol error
                answers[name] = True

    ended(f, start(f, script))
    assert answers == {"moshpit_status": True, "moshpit_brief_update": True, "moshpit_ask": True}


def test_only_done_is_built_for_such_a_run():
    assert tool_names(False, "analyst", done_only=True) == ["moshpit_done"]
    assert [t.name for t in build_tools(Recorder(), False, "analyst", done_only=True)] == ["moshpit_done"]
    assert build_server(Recorder(), False, "analyst", done_only=True)["name"] == "moshpit"


@pytest.mark.parametrize("percentage", [1.0, 95.0], ids=["small context", "full context"])
def test_a_turn_is_the_whole_run(build, percentage):
    f = build
    f.sdk.contexts = [{"totalTokens": 1000 * int(percentage), "maxTokens": 100000, "percentage": percentage}]

    async def script(client, text, run_tools):
        pass

    assert ended(f, start(f, script)) == "finished"
    assert [text for role, text in f.script.calls if role == "analyst"] == [TEXT]  # no handoff, no nudge


def test_it_takes_no_handoff_and_is_not_resumed(build):
    f = build
    mgr = flow(f).get_mgr()
    refused = []

    async def script(client, text, run_tools):
        try:
            await mgr.request_handoff("demo", run_tools.lv.run_id)
        except RunError as e:
            refused.append(e.code)

    run_id = start(f, script)
    ended(f, run_id)

    async def again():
        await mgr.resume_run("demo", run_id, manual=True)

    with pytest.raises(RunError) as e:
        f.c.portal.call(again)
    assert (refused, e.value.code) == (["NOTE_RUN"], "NOTE_RUN_RESUME")


def test_it_is_not_the_analyst_of_discovery(build):
    f = build
    seen = {}

    async def script(client, text, run_tools):
        seen["live"] = flow(f).live_run("demo", "analyst")

    ended(f, start(f, script))
    assert seen == {"live": None}
    with flow(f).conn() as c:  # what the run said is not part of the chat
        assert flow(f).chat(c, "demo")["items"] == []


def test_the_text_is_not_kept_by_moshpit(build):
    f = build

    async def script(client, text, run_tools):
        await run_tools.done("a note", [])

    ended(f, start(f, script))
    with flow(f).conn() as c:
        tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        held = [t for t in tables for row in c.execute(f'SELECT * FROM "{t}"') if "OLD-SESSION-LINE" in str(tuple(row))]
    assert held == []
