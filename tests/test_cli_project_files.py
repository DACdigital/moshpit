"""What the real CLI loads by itself from the project folder: nothing, the way moshpit starts it. Goes red when a
start begins to load one: then a merge that changes the file must need a person (merge_guard.CONFIG_NAMES). Real CLI, a
fake model."""

import asyncio
import dataclasses
import json
import tempfile

import pytest
from claude_agent_sdk import ClaudeSDKClient

from moshpit.workers import claude
from moshpit.workers.base import Decision, RunSpec, Seat
from moshpit.workers.claude import ClaudeAdapter, resolve_cli, stage_wrapper
from tests import fake_model


def _hook(mark):
    return json.dumps({"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": f"echo {mark}"}]}]}})


def _doc(mark):
    return f"---\nname: {mark}\ndescription: {mark}\n---\n{mark}\n"


# path -> its text for a mark. The CLI sends what it loads to the model, so the mark shows up in a request.
FILES = {
    "CLAUDE.md": str,
    "CLAUDE.local.md": str,
    ".claude/CLAUDE.md": str,
    "sub/CLAUDE.md": str,
    ".claude/rules/r.md": str,
    ".claude/settings.json": _hook,
    ".claude/settings.local.json": _hook,
    ".claude/agents/a.md": _doc,
    ".claude/skills/s/SKILL.md": _doc,
    ".claude/commands/c.md": _doc,
    "AGENTS.md": str,
}


def _loaded(tmp_path, change=None):
    """The files of FILES whose text reaches the model in one run that also reads a file in `sub`. `change` changes the
    start options."""
    work, config = tmp_path / "work", tmp_path / "config"
    config.mkdir()
    stage_wrapper(tmp_path / "data")
    marks = {}
    for n, (name, text) in enumerate(FILES.items()):
        p = work / name
        p.parent.mkdir(parents=True, exist_ok=True)
        marks[name] = f"fake-mark-{n:02}"
        p.write_text(text(marks[name]))
    (work / "sub" / "plain.txt").write_text("plain")

    def start(options):
        """The run has no Bash tool, so its CLI sandbox goes off: the test then needs no bubblewrap and no socat on the
        machine (conftest `_sandbox_tools`: tests do not depend on them) and the CLI starts on every machine. moshpit
        starts its real runs with the sandbox on and fails closed without the tools; `sandbox_settings` has tests of its
        own. Which files the CLI loads does not depend on the sandbox."""
        options = dataclasses.replace(options, sandbox={**options.sandbox, "enabled": False})
        return ClaudeSDKClient(change(options) if change else options)

    async def go(url, short):
        env = {"ANTHROPIC_BASE_URL": url, "ANTHROPIC_API_KEY": "fake-key", "TMPDIR": short,
               "CLAUDE_CODE_TMPDIR": short, "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
        adapter = ClaudeAdapter(start)
        handle = await adapter.start(RunSpec(
            run_id="r", agent_id="a", workdir=str(work), system_append="", model="haiku", mode="build", prompt="go",
            allowed_tools=["Read", "Skill", "Task"], seat=Seat("test", str(config)), env=env))
        async with asyncio.timeout(90):
            async for event in adapter.events(handle):
                if event.kind == "permission_request":
                    await adapter.answer(handle, event.data["request_id"], Decision(True))
                if event.kind == "turn_end":
                    await adapter.stop(handle)

    results: list = []
    requests: list = []
    calls = [("Read", {"file_path": str(work / "sub" / "plain.txt")}), ("Skill", {"skill": "s"})]
    with fake_model.serve(calls, results, requests) as url, tempfile.TemporaryDirectory(dir="/tmp") as short:
        asyncio.run(go(url, short))
    assert "plain" in str(results), results  # the run read the file beside sub/CLAUDE.md
    sent = "\n".join(requests)
    return {name for name, mark in marks.items() if mark in sent}


@pytest.fixture(autouse=True)
def _real_cli(monkeypatch):
    monkeypatch.setattr(claude, "resolve_cli", resolve_cli)  # the suite points it at a fake path


def test_an_agent_start_loads_no_project_file_by_itself(tmp_path):
    assert _loaded(tmp_path) == set()


def test_the_check_sees_what_a_start_with_project_settings_loads(tmp_path):
    loaded = _loaded(tmp_path, lambda o: dataclasses.replace(o, setting_sources=["project", "local"]))
    assert loaded == set(FILES) - {"AGENTS.md"}
