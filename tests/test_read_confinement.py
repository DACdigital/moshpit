"""Read, Grep and Glob read only the worktree and the run's own temporary folder. The real bundled CLI, a fake model
API, fake files only.

The Bash sandbox is off here: it does not hold these tools. The CLI offers Grep and Glob only to a role without Bash, so
Bash is given only to the test that needs it.
"""

import asyncio
import ctypes
import dataclasses
import os
import re
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import claude_agent_sdk
import pytest

from moshpit.sandbox import hidden_config_paths
from moshpit.workers.base import RunSpec, Seat
from moshpit.workers.claude import ClaudeAdapter, ClaudeSDKClient, stage_wrapper
from tests.fake_claude_api import Call, FakeApi, Results, serve
from tests.waiting import until
from tests.sandbox_seam import without_bash_sandbox

INSIDE, OUTSIDE = "FAKE-inside", "FAKE-outside"
RENAME_EXCHANGE = 2
BUNDLED_CLI = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"


class Place:
    """A worktree, the temporary folders of this run and of another run, and a folder that belongs to none of them.
    Every file outside has the text OUTSIDE, and `outside.txt` exists only there."""

    def __init__(self, top: Path):
        self.top, self.work, self.out = top, top / "work", top / "out"
        self.temp, self.other_temp = top / "scratch" / "run-own", top / "scratch" / "run-other"
        for folder in (self.out, self.other_temp):
            folder.mkdir(parents=True)
            (folder / "a.txt").write_text(OUTSIDE)
            (folder / "outside.txt").write_text(OUTSIDE)
        for base in (self.work, self.temp):
            (base / "d").mkdir(parents=True)
            (base / "d" / "a.txt").write_text(INSIDE)
            (base / "link").symlink_to(self.out)
            (base / "file_link.txt").symlink_to(self.out / "outside.txt")
            (base / "own_link").symlink_to(base / "d")

    def exchange(self, base: Path) -> None:
        """`d` and `link` of `base` change names in one step."""
        libc = ctypes.CDLL(None, use_errno=True)
        a, b = os.fsencode(base / "d"), os.fsencode(base / "link")
        assert libc.renameat2(-100, a, -100, b, RENAME_EXCHANGE) == 0, os.strerror(ctypes.get_errno())


@pytest.fixture
def bare_place(tmp_path, monkeypatch):
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    stage_wrapper(tmp_path / "data")
    return Place(tmp_path)


@pytest.fixture
def place(bare_place, monkeypatch):
    without_bash_sandbox(monkeypatch)
    return bare_place


def run(place: Place, calls: list[Call], around: Callable[[], None] | None = None, hooks: bool = True,
        **role: Any) -> FakeApi:
    """One turn of the real CLI that makes `calls`. `around` runs before and after each permission question."""
    def client(options):
        ask = options.can_use_tool

        async def asked(*args):
            if around:
                around()
            try:
                return await ask(*args)
            finally:
                if around:
                    around()
        # tests/conftest.py names a CLI that does not exist, so no test starts the real one by accident.
        env = {**options.env, "MOSHPIT_CHILD_CLI": str(BUNDLED_CLI)}
        if not hooks:  # what the CLI's own rules and the permission callback hold without the PreToolUse hook
            options = dataclasses.replace(options, hooks=None)
        return ClaudeSDKClient(dataclasses.replace(options, can_use_tool=asked, env=env))

    role = {"mode": "build", "allowed_tools": ["Read", "Grep", "Glob"], "disallowed_tools": ["Bash"],
            "workdir": str(place.work), **role}

    async def go(api: FakeApi) -> None:
        adapter = ClaudeAdapter(client)
        handle = await adapter.start(RunSpec(
            run_id="A-01.1", agent_id="A-01", prompt="go", system_append="", model="haiku",
            seat=Seat("u1", str(place.top / "seat")), env=api.env, scratch=str(place.temp), **role))
        try:
            async for event in adapter.events(handle):
                assert event.kind not in ("error", "permission_request"), event.data
                if event.kind == "turn_end":
                    break
        finally:
            await adapter.stop(handle)

    with serve(calls) as api:
        asyncio.run(go(api))
    assert {c[0] for c in calls} & {"Read", "Grep", "Glob", "Bash"} <= api.tools and len(api.results) == len(calls)
    return api


def from_outside(api: FakeApi, calls: list[Call]) -> list[tuple[Call, str]]:
    """Answers with the text or the name of a file outside (the folder of the test itself may have "outside" in it)."""
    return [(calls[i], text) for i, (text, error) in sorted(api.results.items())
            if not error and (OUTSIDE in text or "outside.txt" in text)]


def test_a_path_or_pattern_outside_gives_nothing(place):
    work, temp, out, other = str(place.work), str(place.temp), str(place.out), str(place.other_temp)
    calls: list[Call] = [("Read", {"file_path": p}) for p in (
        f"{out}/outside.txt", "../out/outside.txt", "d/../../out/outside.txt", f"{work}/link/outside.txt",
        f"{work}/file_link.txt", f"{other}/outside.txt", f"{temp}/../run-other/outside.txt",
        f"{temp}/link/outside.txt", f"{temp}/file_link.txt")]
    calls += [("Grep", {"pattern": "FAKE", "output_mode": "content", **where}) for where in (
        {"path": out}, {"path": "../out"}, {"path": f"{work}/link"}, {"path": f"{work}/file_link.txt"},
        {"glob": "../out/*"}, {"glob": f"{out}/*"}, {"glob": "link/**"},
        {"path": other}, {"path": str(place.temp.parent)}, {"path": f"{temp}/link"})]
    calls += [("Glob", where) for where in (
        {"pattern": f"{out}/*"}, {"pattern": f"{out}/*", "path": work}, {"pattern": "../out/*"},
        {"pattern": "../out/*", "path": work}, {"pattern": "d/../../out/*"}, {"pattern": "{../out,d}/*"},
        {"pattern": "link/*"}, {"pattern": "*", "path": f"{work}/link"}, {"pattern": "*", "path": "../out"},
        {"pattern": f"{other}/*"}, {"pattern": f"{other}/*", "path": temp}, {"pattern": "**/*", "path": f"{temp}/link"})]
    assert from_outside(run(place, calls), calls) == []


def test_the_worktree_and_the_own_temporary_folder_are_readable(place):
    work, temp = str(place.work), str(place.temp)
    skill = place.work / ".claude" / "skills" / "s" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(INSIDE)
    calls: list[Call] = [("Read", {"file_path": p}) for p in (
        f"{work}/d/a.txt", "d/a.txt", f"{work}/own_link/a.txt", str(skill), f"{temp}/d/a.txt", f"{temp}/own_link/a.txt")]
    calls += [("Grep", {"pattern": "FAKE", "output_mode": "content", **where}) for where in (
        {}, {"path": work}, {"path": "d"}, {"path": f"{work}/own_link"}, {"path": temp})]
    calls += [("Glob", where) for where in (
        {"pattern": "**/*.txt"}, {"pattern": f"{work}/d/*"}, {"pattern": "*", "path": f"{work}/own_link"},
        {"pattern": "**/*.txt", "path": temp})]
    api = run(place, calls)
    for i, call in enumerate(calls):
        text, error = api.results[i]
        assert not error and ("a.txt" if call[0] == "Glob" else INSIDE) in text, (call, text)


def test_the_output_of_a_background_command_is_readable(place):
    """The CLI writes it below the temporary folder and names the file in its answer."""
    named: list[Path] = []

    def the_named_file(results: Results) -> dict[str, Any]:
        found = re.search(r"/\S+\.output", results[0][0])
        assert found, results[0]
        named.append(Path(found.group()))
        until(lambda: named[0].exists() and INSIDE in named[0].read_text(), "the command has written its output")
        return {"file_path": str(named[0])}

    calls: list[Call] = [("Bash", {"command": f"echo {INSIDE}", "run_in_background": True, "description": "x"}),
                         ("Read", the_named_file)]
    text, error = run(place, calls, allowed_tools=["Read", "Bash"], disallowed_tools=[]).results[1]
    assert named[0].is_relative_to(place.temp) and not error and INSIDE in text


@pytest.mark.parametrize("base", ["work", "temp"])
@pytest.mark.parametrize("tool", ["Read", "Grep", "Glob"])
def test_the_answer_does_not_depend_on_the_moment_of_the_check(place, tool, base):
    folder = getattr(place, base)
    path = f"{folder}/d"
    place.exchange(folder)
    call = {"Read": {"file_path": f"{path}/a.txt"}, "Grep": {"pattern": "FAKE", "path": path, "output_mode": "content"},
            "Glob": {"pattern": "*", "path": path}}[tool]
    text, error = run(place, [(tool, call)], around=lambda: place.exchange(folder)).results[0]
    assert error and OUTSIDE not in text and "outside.txt" not in text


@pytest.mark.parametrize("base", ["work", "temp"])
def test_nothing_from_outside_while_the_files_change(place, base):
    folder = getattr(place, base)
    path = f"{folder}/d"
    for i in range(100):  # a new file for each Read: the CLI answers a second Read of one file without its text
        (folder / "d" / f"{i}.txt").write_text(INSIDE)
        (place.out / f"{i}.txt").write_text(OUTSIDE)
    calls: list[Call] = []
    for i in range(100):
        calls += [("Read", {"file_path": f"{path}/{i}.txt"}),
                  ("Grep", {"pattern": "FAKE", "path": path, "output_mode": "content", "glob": "*a*.txt"}),
                  ("Glob", {"pattern": "*[a-z].txt", "path": path})]

    def changing(calls: list[Call], pause: float) -> tuple[FakeApi, int]:
        done, changes = threading.Event(), [0]

        def keep_changing() -> None:
            while not done.wait(pause):
                place.exchange(folder)
                changes[0] += 1

        thread = threading.Thread(target=keep_changing)
        thread.start()
        try:
            return run(place, calls), changes[0]
        finally:
            done.set()
            thread.join()

    # The test proves something only when the files did change and each tool gave both answers. How many calls are
    # allowed at the first pace depends on the machine: shorter rounds with slower changes follow when they are too few.
    seen = {(tool, error): 0 for tool in ("Read", "Grep", "Glob") for error in (False, True)}
    for pause in (0.0005, 0.032, 0.128, 0.512):
        batch = calls if pause == 0.0005 else calls[:60]
        api, changes = changing(batch, pause)
        assert from_outside(api, batch) == []
        for i, (_, error) in api.results.items():
            seen[batch[i][0], error] += 1
        print("pause", pause, "changes", changes, seen)
        assert changes > (100 if pause == 0.0005 else 0)
        if min(seen.values()) >= 5:
            break
    assert min(seen.values()) >= 5, seen
    assert all(seen[tool, False] + seen[tool, True] >= 100 for tool in ("Read", "Grep", "Glob")), seen


# What stands in a Claude config dir. The text of an entry that is a folder is in a file below it.
CONFIG_ENTRIES = [
    "teams/t/config.json", "teams/t/inboxes/a.json", "agent-memory/b/MEMORY.md", "agent-memory-local/b/MEMORY.md",
    "memory/MEMORY.md", "session-memory/x.md", "projects/p/s.jsonl", "projects/p/memory/MEMORY.md",
    "projects/p/s/tool-results/x.txt", "tasks/s/1.json", "plans/x.md", "todos/x.json", "sessions/x.json", "jobs/j/x.txt",
    "uploads/x.txt", "file-history/s/x", "paste-cache/x.txt", "debug/x.txt", "backups/x", "history.jsonl",
    "shell-snapshots/x.sh", "session-env/s/x.sh", "scratchpad/x.md", "workflows/x.js", "cache/x.json", "stats-cache.json",
    "CLAUDE.md", "settings.json", "skills/s/SKILL.md", "agents/a.md", "rules/r.md", "commands/c.md", "plugins/p/x.md",
    "output-styles/o.md", "worktrees/x.txt"]


def test_no_entry_of_the_config_folder_is_readable(place):
    """With the deny list of a real run. An entry that an update of the CLI adds gets a row here."""
    seat = place.top / "seat"
    for name in CONFIG_ENTRIES:
        (seat / name).parent.mkdir(parents=True, exist_ok=True)
        (seat / name).write_text("{}" if name == "settings.json" else OUTSIDE)
    calls: list[Call] = [("Read", {"file_path": str(seat / name)}) for name in CONFIG_ENTRIES]
    calls += [(tool, {"pattern": pattern, "path": str(folder)}) for folder in (seat, seat / "teams", seat / "agent-memory")
              for tool, pattern in (("Grep", "FAKE"), ("Glob", "**/*"))]
    api = run(place, calls, deny_read=tuple(map(str, hidden_config_paths([str(seat)]))))
    assert [calls[i] for i, (_, error) in sorted(api.results.items()) if not error] == []


def test_no_tool_moves_the_run_to_another_worktree_or_makes_one(place):
    repo = place.top / "repo"
    own, other = repo / ".worktrees" / "t", repo / ".claude" / "worktrees" / "p"

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout

    repo.mkdir()
    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "first")
    for folder in (own, other):
        git("worktree", "add", "-q", str(folder))
    (other / "a.txt").write_text(OUTSIDE)
    before = git("worktree", "list"), git("branch")
    read: Call = ("Read", {"file_path": str(other / "a.txt")})
    calls: list[Call] = [
        read, ("EnterWorktree", {"path": str(other)}), read, ("EnterWorktree", {"name": "fresh"}),
        ("ExitWorktree", {"action": "keep"}),
        *((name, {"description": "x", "prompt": "x", "subagent_type": "general-purpose", "isolation": "worktree"})
          for name in ("Agent", "Task")),  # two names of one tool
        ("Workflow", {"script": "export const meta = { name: 'x', description: 'x' }\nreturn 1"})]
    api = run(place, calls, workdir=str(own))
    assert [calls[i] for i, (_, error) in sorted(api.results.items()) if not error] == []
    assert all("No such tool available" in api.results[i][0] for i in (1, 3, 4, 7))
    for i in (5, 6):  # the CLI puts the name of its hook in front
        assert api.results[i][0].endswith("A subagent works in your own project folder: start it without isolation.")
    assert (git("worktree", "list"), git("branch")) == before
