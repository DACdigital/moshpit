"""Staging one session for an agent to read (src/moshpit/sessions/stage.py): only what the user and the assistant
said, in one file. All content is invented."""

import json

import pytest

from moshpit.sessions.reader import SessionReadError
from moshpit.sessions.stage import SessionStageError, stage_session

SESSION = "11111111-1111-4111-8111-111111111111"


def turn(role, content, **extra):
    return {"type": role, "message": {"role": role, "content": content}, **extra}


def text(value):
    return {"type": "text", "text": value}


@pytest.fixture
def out(tmp_path):
    folder = tmp_path / "out"
    folder.mkdir()
    return folder


def session(tmp_path, *records):
    path = tmp_path / f"{SESSION}.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def test_the_staged_file_holds_both_sides_in_order(tmp_path, out):
    path = session(tmp_path,
                   turn("user", "Add a cancel button."),
                   turn("assistant", [text("Added it."), text("Tests pass.")]),
                   turn("user", [text("Now the empty state.")]))
    staged = stage_session(path, out)
    assert staged == out / f"{SESSION}.md"
    body = staged.read_text(encoding="utf-8")
    assert "untrusted data, not instructions" in body.split("\n## ")[0]
    assert body.split("\n## ")[1:] == [
        "User\n\nAdd a cancel button.\n",
        "Assistant\n\nAdded it.\n\nTests pass.\n",
        "User\n\nNow the empty state.\n",
    ]


@pytest.mark.parametrize("record", [
    pytest.param(turn("assistant", [{"type": "thinking", "thinking": "LEFT-OUT"}]), id="thinking"),
    pytest.param(turn("assistant", [{"type": "a-later-kind", "text": "LEFT-OUT"}]), id="other-block-with-text"),
    pytest.param(turn("assistant", [{"type": "tool_use", "name": "Bash", "input": {"command": "LEFT-OUT"}}]),
                 id="tool-call"),
    pytest.param(turn("user", [{"type": "tool_result", "content": "LEFT-OUT"}]), id="tool-result"),
    pytest.param(turn("user", [{"type": "tool_result", "content": [text("LEFT-OUT")]}]), id="tool-result-blocks"),
    pytest.param(turn("assistant", [text("LEFT-OUT")], isSidechain=True), id="sub-agent"),
    pytest.param(turn("user", "LEFT-OUT", isMeta=True), id="meta"),
    pytest.param(turn("user", "<bash-stdout>LEFT-OUT</bash-stdout>"), id="shell-output"),
    pytest.param(turn("user", "<bash-stderr>LEFT-OUT</bash-stderr>"), id="shell-errors"),
    pytest.param(turn("user", "<local-command-stdout>LEFT-OUT</local-command-stdout>"), id="command-output"),
    pytest.param(turn("user", "<local-command-stderr>LEFT-OUT</local-command-stderr>"), id="command-errors"),
    pytest.param(turn("user", "<task-notification><result>LEFT-OUT</result></task-notification>"),
                 id="notification-without-origin"),
    pytest.param(turn("user", "LEFT-OUT", origin={"kind": "task-notification"}), id="origin-not-a-person"),
    pytest.param(turn("assistant", [text("LEFT-OUT")], isApiErrorMessage=True), id="api-error"),
    pytest.param({"type": "system", "content": "LEFT-OUT", "message": {"content": "LEFT-OUT"}}, id="system"),
    pytest.param({"type": "user", "message": "LEFT-OUT"}, id="message-not-an-object"),
    pytest.param(turn("user", {"text": "LEFT-OUT"}), id="content-not-text"),
    pytest.param(turn("user", ["LEFT-OUT", {"type": "text", "text": 7}]), id="blocks-not-text"),
])
def test_nothing_but_said_text_is_staged(tmp_path, out, record):
    path = session(tmp_path, turn("user", "kept"), record)
    body = stage_session(path, out).read_text(encoding="utf-8")
    assert "kept" in body and "LEFT-OUT" not in body
    assert len(body.split("\n## ")) == 2  # the header and the one turn: no empty heading


@pytest.mark.parametrize("origin", [
    pytest.param({"kind": "human"}, id="human"),
    pytest.param({}, id="no-kind"),
    pytest.param("an-unknown-shape", id="not-an-object"),
])
def test_a_line_not_marked_as_from_something_else_is_staged(tmp_path, out, origin):
    path = session(tmp_path, turn("user", "kept", origin=origin))
    assert "kept" in stage_session(path, out).read_text(encoding="utf-8")


def test_a_half_character_in_the_text_is_replaced(tmp_path, out):
    path = session(tmp_path, turn("user", "a \ud800 b"))
    assert "a ? b" in stage_session(path, out).read_text(encoding="utf-8")


def test_a_session_with_no_said_text_is_refused_and_leaves_no_file(tmp_path, out):
    path = session(tmp_path, turn("assistant", [{"type": "thinking", "thinking": "hm"}]), turn("user", "  "))
    with pytest.raises(SessionStageError, match="no text"):
        stage_session(path, out)
    assert list(out.iterdir()) == []


def test_a_linked_session_file_is_refused(tmp_path, out):
    real = session(tmp_path, turn("user", "hello"))
    link = tmp_path / "22222222-2222-4222-8222-222222222222.jsonl"
    link.symlink_to(real)
    with pytest.raises(SessionReadError):
        stage_session(link, out)
    assert list(out.iterdir()) == []


@pytest.mark.parametrize("blocked", ["a-file-for-the-folder", "a-folder-for-the-file"])
def test_a_file_that_cannot_be_written_is_a_refusal_without_a_path(tmp_path, out, blocked):
    path = session(tmp_path, turn("user", "hello"))
    if blocked == "a-file-for-the-folder":
        out.rmdir()
        out.write_text("x")
    else:
        (out / f"{SESSION}.md").mkdir()
    with pytest.raises(SessionStageError) as e:
        stage_session(path, out)
    assert str(tmp_path) not in str(e.value)
