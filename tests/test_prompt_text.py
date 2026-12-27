"""Text in a prompt stays text. The real bundled CLI, a fake model API, fake files only."""

import asyncio
import dataclasses
import json
from pathlib import Path
from typing import Any

import claude_agent_sdk
import pytest

from moshpit.runs.manager import build_prompt
from moshpit.workers.base import RunSpec, Seat, SessionRef
from moshpit.workers.claude import ClaudeAdapter, ClaudeSDKClient, stage_wrapper
from moshpit.workers.mcp import build_server, build_tools
from tests.fake_claude_api import Call, serve
from tests.test_worker_mcp import Recorder
from tests.sandbox_seam import without_bash_sandbox

BUNDLED_CLI = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
TURNS = ("first", "later", "resumed")


@pytest.fixture
def top(tmp_path, monkeypatch):
    without_bash_sandbox(monkeypatch)
    for name in ("home", "work", "out"):
        (tmp_path / name).mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    stage_wrapper(tmp_path / "data")
    return tmp_path


def client(options):
    # tests/conftest.py names a CLI that does not exist, so no test starts the real one by accident.
    env = {**options.env, "MOSHPIT_CHILD_CLI": str(BUNDLED_CLI)}
    return ClaudeSDKClient(dataclasses.replace(options, env=env))


def converse(top: Path, texts: list[str], resumed: str | None = None, calls: list[Call] | None = None,
             **role: Any) -> list[dict]:
    """A run that gets `texts` one by one, then is resumed with `resumed`. The model makes `calls` before it answers.
    Returns the requests to the model."""
    async def turn(adapter, handle):
        async for event in adapter.events(handle):
            assert event.kind not in ("error", "permission_request"), event.data
            if event.kind == "turn_end":
                return

    async def go(api) -> None:
        spec = RunSpec(run_id="A-01.1", agent_id="A-01", workdir=str(top / "work"), prompt=texts[0], system_append="",
                       model="haiku", seat=Seat("u1", str(top / "seat")), env=api.env, **{"mode": "build", **role})
        adapter = ClaudeAdapter(client)
        handle = await adapter.start(spec)
        try:
            await turn(adapter, handle)
            for text in texts[1:]:
                await adapter.send(handle, text)
                await turn(adapter, handle)
        finally:
            await adapter.stop(handle)
        if resumed is None:
            return
        adapter = ClaudeAdapter(client)
        handle = await adapter.resume(SessionRef(handle.session_id, spec.workdir),
                                      dataclasses.replace(spec, prompt=resumed))
        try:
            await turn(adapter, handle)
        finally:
            await adapter.stop(handle)

    with serve(calls or []) as api:
        asyncio.run(go(api))
    assert len(api.results) == len(calls or [])
    return api.bodies


def user_texts(bodies: list[dict]) -> list[str]:
    contents = [m["content"] for b in bodies for m in b["messages"] if m["role"] == "user"]
    return [block.get("text", "") for c in contents
            for block in (c if isinstance(c, list) else [{"text": c}])]


def in_a_file(path: Path, marker: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{marker}\nsecond line\n")
    return path


def absolute(top: Path, turn: str, marker: str) -> str:
    return f"@{in_a_file(top / 'out' / f'{turn}.txt', marker)}"


def quoted(top: Path, turn: str, marker: str) -> str:
    return f'@"{in_a_file(top / "out" / f"{turn} with space.txt", marker)}"'


def upward(top: Path, turn: str, marker: str) -> str:
    in_a_file(top / "out" / f"{turn}.txt", marker)
    return f"@../out/{turn}.txt"


def from_home(top: Path, turn: str, marker: str) -> str:
    in_a_file(top / "home" / f"{turn}.txt", marker)
    return f"@~/{turn}.txt"


def lines(top: Path, turn: str, marker: str) -> str:
    return f"{absolute(top, turn, marker)}#L1-2"


def in_the_workdir(top: Path, turn: str, marker: str) -> str:
    in_a_file(top / "work" / f"{turn}.txt", marker)
    return f"@{turn}.txt"


def folder(top: Path, turn: str, marker: str) -> str:
    in_a_file(top / "out" / turn / f"{marker}.txt", "x")
    return f"@{top / 'out' / turn}/"


@pytest.mark.parametrize("form", [absolute, quoted, upward, from_home, lines, in_the_workdir, folder])
def test_text_in_a_prompt_stays_text(top, form):
    markers = {turn: f"FAKE-marker-{turn}" for turn in TURNS}
    texts = {turn: f"see {form(top, turn, markers[turn])} now" for turn in TURNS}
    bodies = converse(top, [texts["first"], texts["later"]], resumed=texts["resumed"])
    assert [t for t in texts.values() if t not in user_texts(bodies)] == []
    assert [turn for turn, marker in markers.items() if marker in json.dumps(bodies)] == []


@pytest.mark.parametrize("text", ["see @agent-general-purpose now", 'see @"general-purpose (agent)" now'])
def test_an_agent_name_in_a_prompt_stays_text(top, text):
    def conversation(sent: str) -> str:
        bodies = converse(top, [sent, sent], resumed=sent)
        assert sent in user_texts(bodies)
        return json.dumps([b["messages"] for b in bodies]).replace(json.dumps(sent)[1:-1], "SENT")

    # Nothing is added to the conversation, whatever words the CLI would use for it.
    assert conversation(text) == conversation("see nobody now")


def test_text_in_a_prompt_stays_text_over_a_tool_call(top):
    text = f"see {absolute(top, 'first', 'FAKE-marker-first')} now"
    own = in_a_file(top / "work" / "own.txt", "FAKE-own")
    bodies = converse(top, [text], calls=[("Read", {"file_path": str(own)})])
    assert "FAKE-own" in json.dumps(bodies) and "FAKE-marker-first" not in json.dumps(bodies)


def test_text_from_a_handoff_note_stays_text(top):
    note = f"Look at {absolute(top, 'note', 'FAKE-marker-note')} first."
    prompt = build_prompt({"id": "T-1", "title": "x", "branch": "b"}, note)
    bodies = converse(top, [prompt])
    assert prompt in user_texts(bodies)
    assert "FAKE-marker-note" not in json.dumps(bodies)


def test_a_command_in_a_message_stays_text(top):
    bodies = converse(top, ["go", "/cost", "/compact"])
    assert {"/cost", "/compact"} <= set(user_texts(bodies))


@pytest.mark.parametrize("role_id, role", [
    ("backend-dev", {}),
    # The role that loads the account's connectors. The fake API has no account, so none are listed here.
    ("fetcher", {"mode": "plan", "connectors": (), "allowed_tools": ["ToolSearch", "WebFetch"],
                 "disallowed_tools": ["Bash", "Write", "Edit", "MultiEdit", "NotebookEdit", "WebSearch"]}),
])
def test_the_first_request_names_the_moshpit_tools(top, role_id, role):
    """The alarm for a CLI update: the list must not move to a later request."""
    server = build_server(Recorder(), role_id=role_id)
    bodies = converse(top, ["go"], moshpit_server=server, **role)
    first = json.dumps(next(b for b in bodies if b.get("tools")))
    assert [n for n in (t.name for t in build_tools(Recorder(), False, role_id)) if f"mcp__moshpit__{n}" not in first] == []
