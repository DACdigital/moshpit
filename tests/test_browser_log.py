"""What of a moshpit_browser call reaches the run's events (workers/browser_log.py): no typed text, no secrets."""

import asyncio
import json

import pytest

from moshpit.workers.claude import ClaudeAdapter
from tests.fakes import FakeSDK, result_msg, tool_msg, tool_result_msg
from tests.test_claude_adapter import collect, spec

TOOL = "mcp__moshpit__moshpit_browser"


def logged(tmp_path, given, result="filled", is_error=False, name=TOOL):
    """The input and the result summary of one call, as the run's events have them."""
    async def behavior(client, text):
        yield tool_msg(name, given)
        yield tool_result_msg(content=result, is_error=is_error)
        yield result_msg(cost=0.1, tokens=(1, 1))

    a = ClaudeAdapter(FakeSDK(behavior))

    async def go():
        h = await a.start(spec(tmp_path))
        events = await collect(a, h)
        await a.stop(h)
        return events

    events = {e.kind: e.data for e in asyncio.run(go())}
    return events["tool_call"]["input"], events["tool_result"]["summary"]


def test_typed_text_is_not_kept(tmp_path):
    given, said = logged(tmp_path, {"action": "fill", "target": "#pw", "text": "hunter2"}, "filled (a password field)")
    assert given == {"action": "fill", "target": "#pw", "text": "<not kept>"}
    assert said == "filled (a password field)"


def test_only_what_the_tool_takes_is_kept(tmp_path):
    given, _ = logged(tmp_path, {"action": "fill", "target": ["hunter2"], "password": "hunter2", "size": "phone"})
    assert given == {"action": "fill", "size": "phone"}


@pytest.mark.parametrize("path, shown", [
    ("/login?user=ada&password=hunter2", "/login?..."),
    ("/a#token-hunter2", "/a#..."),
    ("/a?x=hunter2#y", "/a?..."),
    ("/settings", "/settings"),
])
def test_a_path_keeps_no_query_and_no_fragment(tmp_path, path, shown):
    given, _ = logged(tmp_path, {"action": "open", "path": path})
    assert given == {"action": "open", "path": shown}


def test_secrets_are_hidden_in_what_is_kept(tmp_path):
    key = "ghp_" + "FAKE1234" * 5
    given, said = logged(tmp_path, {"action": "click", "target": f"text={key}"},
                         [{"type": "text", "text": f"mark\npassword: hunter2\nkey {key}\nmark end"}])
    assert key not in json.dumps(given) and given["target"].startswith("text=")
    assert key not in said and "hunter2" not in said and said.startswith("mark\n")


def test_a_secret_at_the_cut_is_hidden_before_the_cut(tmp_path):
    jwt = "eyJFAKE.eyJFAKE.FAKEsig"  # cut in the middle it no longer looks like one
    given, said = logged(tmp_path, {"action": "click", "target": "t" * 190 + " " + jwt}, "x" * 490 + " " + jwt)
    assert "eyJ" not in json.dumps(given) and "eyJ" not in said


def test_a_long_target_and_a_long_result_are_cut(tmp_path):
    given, said = logged(tmp_path, {"action": "click", "target": "ab " * 300}, "ab " * 300)
    assert len(given["target"]) == 200 and len(said) == 500


def test_a_short_key_with_dashes_is_hidden(tmp_path):
    _, said = logged(tmp_path, {"action": "read"}, "sk-FAKE-aaaa-bbbb")
    assert said == "<secret>"


def test_a_refused_call_keeps_nothing_it_may_have_quoted(tmp_path):
    _, said = logged(tmp_path, {"action": "fill", "target": "#pw", "text": 1234567},
                     "1234567 is not of type 'string'", is_error=True)
    assert said == "the call was refused"


def test_a_picture_leaves_no_bytes(tmp_path):
    _, said = logged(tmp_path, {"action": "picture", "size": "phone"},
                     [{"type": "image", "data": "QUJD", "mimeType": "image/png"}])
    assert said == ""


def test_other_tools_are_logged_as_they_are(tmp_path):
    given, said = logged(tmp_path, {"text": "password: hunter2"}, "password: hunter2", name="mcp__moshpit__moshpit_note")
    assert given == {"text": "password: hunter2"} and said == "password: hunter2"
