"""Unit tests for reading a session transcript: a repeated message id counts once, sidechain and bad
JSON lines are skipped, the context sums, and find gives None for a session that is not there."""

import json

import pytest

from moshpit.runs import transcript


def _assistant(mid, usage, *tools, sidechain=False):
    """One assistant line as Claude Code writes it: a message id, its usage and tool_use content blocks."""
    return {"type": "assistant", "isSidechain": sidechain, "message": {
        "id": mid, "usage": usage,
        "content": [{"type": "tool_use", "id": t, "name": n, "input": {}} for t, n in tools]}}


def _write(root, session_id, lines):
    """Write the lines as JSONL under root/-some-project/<session_id>.jsonl; a str line goes in verbatim."""
    d = root / "-some-project"
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{session_id}.jsonl"
    path.write_text("\n".join(x if isinstance(x, str) else json.dumps(x) for x in lines) + "\n")
    return path


def test_repeated_message_id_counts_usage_and_tool_once(tmp_path):
    """One API message is written as several lines with the same message id and usage: the usage counts
    once (not per line) and a tool id seen before is not added to tool_calls again."""
    u = {"input_tokens": 100, "output_tokens": 40, "cache_read_input_tokens": 1000,
         "cache_creation_input_tokens": 50}
    text = _assistant("m1", u)
    text["message"]["content"] = [{"type": "text", "text": "hi"}]  # not a tool call
    path = _write(tmp_path, "sess", [
        _assistant("m1", u, ("t1", "Read")),
        text,
        _assistant("m1", u, ("t1", "Read")),
        _assistant("m2", {"input_tokens": 50, "output_tokens": 20}, ("t2", "Bash")),
    ])
    s = transcript.summarize(path)
    assert s.calls == 2
    assert s.tokens_in == 150  # 100 + 50, not 350
    assert s.tokens_out == 60  # 40 + 20, not 120
    assert s.cache_read == 1000
    assert s.cache_write == 50
    assert s.tool_calls == [{"id": "t1", "name": "Read"}, {"id": "t2", "name": "Bash"}]


@pytest.mark.parametrize("bad", [
    "{not json",
    "",
    "[1, 2]",
    '"a string"',
    json.dumps({"type": "user", "message": {"id": "u1", "usage": {"input_tokens": 999,
                                                                   "output_tokens": 9}}}),
    json.dumps(_assistant("s1", {"input_tokens": 999}, ("tS", "Read"), sidechain=True)),
], ids=["not-json", "empty-line", "json-list", "json-string", "not-assistant", "sidechain"])
def test_skipped_line_contributes_nothing(tmp_path, bad):
    """A line that is not JSON, not an object, not an assistant message or a sidechain message is left
    out whole: no tokens, no call and no tool call from it. The good line after it still counts."""
    path = _write(tmp_path, "sess", [
        bad,
        _assistant("m1", {"input_tokens": 10, "output_tokens": 5}, ("t1", "Read")),
    ])
    s = transcript.summarize(path)
    assert s.calls == 1
    assert s.tokens_in == 10
    assert s.tokens_out == 5
    assert s.cache_read == 0
    assert s.cache_write == 0
    assert s.tool_calls == [{"id": "t1", "name": "Read"}]


def test_bad_byte_does_not_stop_the_read(tmp_path):
    """A byte that is not UTF-8 does not make summarize raise: the good line after it still counts."""
    path = tmp_path / "sess.jsonl"
    good = json.dumps(_assistant("m1", {"input_tokens": 10, "output_tokens": 5}))
    path.write_bytes(b"\xff\n" + good.encode() + b"\n")
    s = transcript.summarize(path)
    assert (s.calls, s.tokens_in, s.tokens_out) == (1, 10, 5)


def test_context_sum_and_max_per_call(tmp_path):
    """context_sum adds, per call, input + cache read + cache write; context_max is the largest single
    call. A usage without context keys contributes 0 to both."""
    path = _write(tmp_path, "sess", [
        _assistant("m1", {"input_tokens": 100, "cache_read_input_tokens": 1000,
                          "cache_creation_input_tokens": 50, "output_tokens": 40}),
        _assistant("m2", {"input_tokens": 50, "cache_read_input_tokens": 500,
                          "cache_creation_input_tokens": 0}),
        _assistant("m3", {"output_tokens": 7}),
    ])
    s = transcript.summarize(path)
    assert s.calls == 3
    assert s.context_sum == 1700  # 1150 + 550 + 0
    assert s.context_max == 1150
    assert s.tokens_out == 47  # 40 + 0 + 7


def test_find_returns_none_when_the_session_is_not_there(tmp_path):
    """find gives None for a session id with no file, for a missing or empty session id and for a root
    that is not a folder."""
    _write(tmp_path, "sess-a", [_assistant("m1", {"input_tokens": 1})])
    not_a_dir = tmp_path / "a-file"
    not_a_dir.write_text("x")
    assert transcript.find(tmp_path, "sess-b") is None
    assert transcript.find(tmp_path, None) is None
    assert transcript.find(tmp_path, "") is None
    assert transcript.find(tmp_path / "no-such-dir", "sess-a") is None
    assert transcript.find(not_a_dir, "sess-a") is None


def test_find_returns_the_session_file_when_it_is_there(tmp_path):
    """The control for the misses above: the same find on a session that was written returns its file."""
    path = _write(tmp_path, "sess-a", [_assistant("m1", {"input_tokens": 1})])
    assert transcript.find(tmp_path, "sess-a") == path