"""What the reviewer is told of the builder's browser when no browser answered it."""

import json

import pytest

from moshpit.flow import evidence
from tests.fakes import init_msg, result_msg, text_msg, tool_msg, tool_result_msg
from tests.flow_env import GOOD_ADD, commit_in, role_of, run_git, tools_of

TOOL = "mcp__moshpit__moshpit_browser"
NONE = "no browser: the app did not start. Go on without it."


def used(*results, name=TOOL):
    """The log of one call per result: its text, and False when the call was refused."""
    events = []
    for at, result in enumerate(results):
        said, ok = (result, True) if isinstance(result, str) else result
        events += [("tool_call", {"id": f"b{at}", "name": name, "input": {}}),
                   ("tool_result", {"id": f"b{at}", "ok": ok, "summary": said})]
    return events


@pytest.mark.parametrize("events, mark", [
    ([], "browser not used or not offered"),
    (used(("the call was refused", False)), "browser calls were refused and none worked"),
    (used(NONE, name="Bash"), "browser not used or not offered"),
    (used(NONE)[:1], "no result of the browser in the log"),
    (used(NONE, NONE)[:3], "no browser: the app did not start"),
    (used(NONE), "no browser: the app did not start"),
    (used("no browser: first. Go on without it.", NONE), "no browser: the app did not start"),
    (used(NONE, "at http://127.0.0.1:1/"), None),
    (used("filled", "no browser: this run has used its 200 browser actions. Go on without it."), None),
    (used("not done: nothing matches"), None),
], ids=["no-call", "only-refused", "another-tool", "no-result", "one-result-missing", "none-to-be-had", "the-last-reason", "got-one-later",
        "had-one-before", "a-browser-that-answered"])
def test_the_mark_of_a_builders_log(events, mark):
    assert evidence.browser_mark(events) == mark


def review_prompt(f, *, switch, ui, result=None):
    """The reviewer's start message after a builder that used its browser once when `result` is given."""
    prompts = []
    if not switch:
        path = f.repo / ".moshpit" / "project.yaml"
        path.write_text(path.read_text() + "agent_browser: false\n")
        run_git(f.repo, "commit", "-q", "-am", "no browser for builders")

    async def behavior(client, text):
        if role_of(client) != "backend-dev":
            async for m in f.script.behavior(client, text):
                yield m
            return
        yield init_msg()
        if result:
            yield tool_msg(TOOL, {"action": "read"}, id="b1")
            yield tool_result_msg(id="b1", content=result)
        commit_in(client.options.cwd, {"add.py": GOOD_ADD})
        await tools_of(client).done("implemented", [], None)
        yield text_msg("turn over")
        yield result_msg()

    async def reviewer(client, text, tools):
        prompts.append(text)
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    tid = f.plan_and_approve_specs()[0]
    if ui:
        with f.c.app.state.flow.conn() as c:
            c.execute("UPDATE task SET owns = ? WHERE id = ?", (json.dumps(["ui", "add.py"]), tid))
            c.commit()
    f.sdk.behavior = behavior
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: f.sql("SELECT 1 FROM review"), "the review", 60)
    return prompts[0]


@pytest.mark.parametrize("result, line", [
    (None, "The builder's browser: browser not used or not offered.\n"),
    (NONE, "The builder's browser: no browser: the app did not start.\n"),
], ids=["not-used", "none-to-be-had"])
def test_the_reviewer_is_told(build_api, result, line):
    client, f = build_api()
    with client:
        assert line in review_prompt(f, switch=True, ui=True, result=result)


@pytest.mark.parametrize("switch, ui", [(False, True), (True, False)], ids=["switched-off", "not-a-ui-task"])
def test_without_a_browser_to_have_nothing_is_said(build_api, switch, ui):
    client, f = build_api()
    with client:
        assert "builder's browser" not in review_prompt(f, switch=switch, ui=ui)
