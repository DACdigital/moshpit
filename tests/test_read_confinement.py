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
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import claude_agent_sdk
import pytest

from moshpit.workers.base import RunSpec, Seat
from moshpit.workers.claude import ClaudeAdapter, ClaudeSDKClient, stage_wrapper
from tests.fake_claude_api import Call, FakeApi, Results, serve
from tests.waiting import until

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
def place(tmp_path, monkeypatch):
    monkeypatch.setenv("MOSHPIT_BASH_SANDBOX", "0")
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    stage_wrapper(tmp_path / "data")
    return Place(tmp_path)


def run(place: Place, calls: list[Call], around: Callable[[], None] | None = None, **role: Any) -> FakeApi:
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
        return ClaudeSDKClient(dataclasses.replace(options, can_use_tool=asked, env=env))

    role = {"allowed_tools": ["Read", "Grep", "Glob"], "disallowed_tools": ["Bash"], **role}

    async def go(api: FakeApi) -> None:
        adapter = ClaudeAdapter(client)
        handle = await adapter.start(RunSpec(
            run_id="A-01.1", agent_id="A-01", workdir=str(place.work), prompt="go", system_append="", model="haiku",
            mode="build", seat=Seat("u1", str(place.top / "seat")), env=api.env, scratch=str(place.temp), **role))
        try:
            async for event in adapter.events(handle):
                assert event.kind not in ("error", "permission_request"), event.data
                if event.kind == "turn_end":
                    break
        finally:
            await adapter.stop(handle)

    with serve(calls) as api:
        asyncio.run(go(api))
    assert {c[0] for c in calls} <= api.tools and len(api.results) == len(calls)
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
    done, changes = threading.Event(), [0]

    def keep_changing() -> None:
        while not done.wait(0.0005):
            place.exchange(folder)
            changes[0] += 1

    thread = threading.Thread(target=keep_changing)
    thread.start()
    try:
        api = run(place, calls)
    finally:
        done.set()
        thread.join()
    good = {tool: sum(not error for i, (_, error) in api.results.items() if calls[i][0] == tool)
            for tool in ("Read", "Grep", "Glob")}
    refused = sum(error for _, error in api.results.values())
    print(good, "refused", refused, "changes", changes[0])
    assert from_outside(api, calls) == []
    # The test proves something only when the files did change and both answers were seen.
    assert changes[0] > 100 and refused and all(n >= 5 for n in good.values())
