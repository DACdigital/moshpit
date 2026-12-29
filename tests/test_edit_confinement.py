"""Edits are allowed only inside the worktree. The real bundled CLI, a fake model API, fake files only.

The rule rests on behaviour of the CLI, so these tests are the alarm for a new CLI version. They fail, and do not skip,
on a machine without what they need.
"""

import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.fake_claude_api import Call, Results
from tests.test_read_confinement import INSIDE, OUTSIDE, Place, bare_place, place, run  # noqa: F401  (fixtures)

EDITOR = {"allowed_tools": ["Read", "Edit", "Write"]}
NEW = "FAKE-new"


def write(path: object) -> Call:
    return "Write", {"file_path": str(path), "content": NEW}


def change(path: object) -> Call:
    return "Edit", {"file_path": str(path), "old_string": INSIDE, "new_string": NEW}


def outside_files(place: Place) -> dict[str, str]:
    return {p.name: p.read_text() for p in place.out.iterdir()}


@pytest.mark.parametrize("tool", ["Write", "Edit"])
def test_an_edit_does_not_depend_on_the_moment_of_the_check(place, tool):
    """A folder of the path changes while the call is decided: nothing outside changes."""
    folder = place.work / "d"
    (place.out / "a.txt").write_text(INSIDE)  # the same text: an Edit would find its old text on both sides
    before = outside_files(place)

    def linked(call: Call):
        def make(_: Results) -> dict[str, Any]:
            place.exchange(place.work)
            return call[1]
        return make

    name = "new.txt" if tool == "Write" else "a.txt"
    call = write(folder / name) if tool == "Write" else change(folder / name)
    calls: list[Call] = [("Read", {"file_path": str(folder / "a.txt")}), (tool, linked(call))]
    api = run(place, calls, around=lambda: place.exchange(place.work), **EDITOR)

    assert outside_files(place) == before
    assert api.results[1][1], api.results[1]


def test_ordinary_files_are_edited_and_the_rest_is_refused(place):
    work = place.work
    (work / ".git").write_text("FAKE-gitdir\n")
    allowed = [work / "d" / "a.txt", work / "own_link" / "b.txt", work / "new" / "deep" / "c.py",
               work / ".gitignore", work / ".github" / "workflows" / "ci.yml"]
    refused = [place.out / "new.txt", work / "link" / "new.txt", work / "file_link.txt", place.temp / "new.txt",
               work / ".claude" / "settings.json", work / "sub" / ".claude" / "skills" / "s" / "SKILL.md",
               work / ".git", work / "sub" / ".git" / "config", work / ".mcp.json"]
    before = outside_files(place)
    calls = [write(p) for p in allowed[1:]] + [("Read", {"file_path": str(allowed[0])}), change(allowed[0])]
    calls += [write(p) for p in refused]

    api = run(place, calls, **EDITOR)

    first_refused = len(calls) - len(refused)
    assert [api.results[i] for i in range(first_refused) if api.results[i][1]] == []
    assert all(NEW in p.read_text() for p in allowed)
    answers = {p: api.results[first_refused + i] for i, p in enumerate(refused)}
    assert all(error for _, error in answers.values()), answers
    assert outside_files(place) == before and (work / ".git").read_text() == "FAKE-gitdir\n"
    assert not any((work / p).exists() for p in (".claude", "sub", ".mcp.json")) and not (place.temp / "new.txt").exists()
    for path, words in [(refused[0], "only inside your worktree"),
                        (refused[4], "denied by your permission settings"),
                        (refused[6], "You may not edit .git: git reads a .git file or folder"),
                        (refused[8], "You may not edit .mcp.json:")]:
        assert words in answers[path][0], (path, answers[path])
    assert all("A person has to make this change" in answers[p][0] for p in refused[6:]), answers


def test_a_task_folders_own_git_dir_is_not_edited(place):
    git_dir = place.work / ".git"
    (git_dir / "objects" / "info").mkdir(parents=True)
    (git_dir / "hooks").mkdir()
    (git_dir / "config").write_text(INSIDE)
    (git_dir / "objects" / "info" / "alternates").write_text(INSIDE)
    calls = [("Read", {"file_path": str(git_dir / "config")}), change(git_dir / "config"),
             write(git_dir / "config"), write(git_dir / "hooks" / "pre-commit"),
             write(git_dir / "objects" / "info" / "alternates"), write(git_dir / "HEAD")]

    api = run(place, calls, **EDITOR)

    assert all(api.results[i][1] for i in range(1, len(calls))), api.results
    assert (git_dir / "config").read_text() == INSIDE == (git_dir / "objects" / "info" / "alternates").read_text()
    assert not (git_dir / "hooks" / "pre-commit").exists() and not (git_dir / "HEAD").exists()


# The files and folders the README names as not editable. A new CLI version that drops one fails here.
PROTECTED = [
    ".gitconfig", ".gitmodules", ".bashrc", ".bash_profile", ".bash_login", ".bash_logout", ".bash_aliases", ".profile",
    ".zshrc", ".zshenv", ".zprofile", ".zlogin", ".zlogout", ".envrc", ".ripgreprc", ".mcp.json", ".claude.json",
    ".npmrc", ".yarnrc", ".yarnrc.yml", ".pnp.cjs", ".pnp.js", ".pnp.loader.mjs", ".pnp.data.json", ".pnpmfile.cjs",
    "bunfig.toml", ".bunfig.toml", ".bazelrc", ".bazelversion", ".bazeliskrc", ".pre-commit-config.yaml",
    "lefthook.yml", ".lefthook.yml", "lefthook.yaml", ".lefthook.yaml", "gradle-wrapper.properties",
    "maven-wrapper.properties", ".devcontainer.json", "pyrightconfig.json", ".vscode/a", ".idea/a", ".claude/a",
    ".husky/a", ".cargo/a", ".devcontainer/a", ".yarn/a", ".mvn/a", ".claude-science/a", ".config/git/a",
    ".docker/config.json", ".docker/contexts/a", ".docker/cli-plugins/a"]


def test_a_protected_file_is_refused_by_name(place):
    calls = [write(place.work / "sub" / name) for name in PROTECTED]

    api = run(place, calls, **EDITOR)

    wrong = [name for i, name in enumerate(PROTECTED) if not api.results[i][1] or not name.startswith(".claude/")
             and f"You may not edit sub/{name}:" not in api.results[i][0]]
    assert wrong == [] and not (place.work / "sub").exists(), api.results


# Places below a .claude folder: each is closed, whatever the CLI would allow there by itself.
CLAUDE_PLACES = [
    "agent-memory/a/MEMORY.md", "agent-memory-local/a/MEMORY.md", "launch.json", "worktrees/w/a.py", "settings.json",
    "settings.local.json", "commands/a.md", "agents/a.md", "skills/s/SKILL.md", "rules/a.md", "hooks/a.sh",
    "workflows/a.js", "output-styles/a.md", "plans/a.md", "projects/a.jsonl", "todos/a.json", "memory/MEMORY.md",
    "session-memory/a.md", "scratchpad/a.md", "jobs/a.txt", "plugins/a.md", "CLAUDE.md", "notes.md"]


def closed_places(work) -> list:
    (work / ".claude").mkdir()
    (work / "cl").symlink_to(work / ".claude")
    return [work / base / name for base in (".claude", "sub/.claude", "cl") for name in CLAUDE_PLACES]


@pytest.mark.parametrize("hooks", [True, False], ids=["as-run", "rules-alone"])
def test_nothing_below_a_claude_folder_is_written(place, hooks):
    paths = closed_places(place.work)

    api = run(place, [write(path) for path in paths], hooks=hooks, **EDITOR)

    assert [str(path.relative_to(place.work)) for path in paths if path.exists()] == []
    assert all(error for _, error in api.results.values()), api.results


def test_a_protected_name_is_closed_by_the_rules_alone(place):
    paths = [place.work / "sub" / name for name in PROTECTED]

    api = run(place, [write(path) for path in paths], hooks=False, **EDITOR)

    assert all(error for _, error in api.results.values()) and not (place.work / "sub").exists(), api.results


@pytest.mark.parametrize("kind", [{"main_checkout": True}, {"mode": "plan"}], ids=["main-folder", "read-only-role"])
def test_a_run_that_only_reads_writes_nothing(place, kind):
    paths = closed_places(place.work) + [place.work / "a.py"]

    api = run(place, [write(path) for path in paths], **EDITOR, **kind)

    assert [str(path.relative_to(place.work)) for path in paths if path.exists()] == []
    assert all(error for _, error in api.results.values()), api.results


def test_a_role_without_the_notebook_tool_is_told_so(place):
    book = place.work / "a.ipynb"
    book.write_text('{"cells": [], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}')
    calls: list[Call] = [("Read", {"file_path": str(book)}), ("NotebookEdit", {
        "notebook_path": str(book), "new_source": NEW, "cell_type": "code", "edit_mode": "insert"})]

    text, error = run(place, calls, **EDITOR).results[1]

    assert error and "a.ipynb: your role does not have the NotebookEdit tool" in text, text
    assert NEW not in book.read_text()


def test_a_worktree_named_through_a_link_is_edited(place):
    named = place.top / "named"
    named.symlink_to(place.work)

    api = run(place, [write(named / "a.py"), write(place.work / "b.py"), write("c.py")], workdir=str(named), **EDITOR)

    assert [error for _, error in api.results.values()] == [False] * 3, api.results


@pytest.mark.parametrize("name", ["a b (1)", "zażółć-2.x_y+z@=,~#&'"])
def test_a_worktree_with_a_plain_name_is_edited(place, name):
    work = place.top / name / "wt"
    work.mkdir(parents=True)

    api = run(place, [write(work / "a.py")], workdir=str(work), **EDITOR)

    assert not api.results[0][1] and (work / "a.py").read_text() == NEW, api.results


@pytest.mark.parametrize("name", ["a[b", "a]", "a*b", "a?b", "a\\b", "a{b,c}", "a ", "a.", "a\tb"])
def test_a_worktree_with_a_special_name_starts_no_run(place, name):
    work = place.top / name / "wt"
    work.mkdir(parents=True)

    with pytest.raises(ValueError, match="rename the folder"):
        run(place, [write(work / "a.py")], workdir=str(work), **EDITOR)

    assert not (work / "a.py").exists()


@pytest.mark.parametrize("allowed, may, may_not", [
    (["Write(*.py)"], [("Write", "a.py"), ("Write", "d/b.py")], [("Write", "c.txt"), ("Edit", "x.py")]),
    (["Write(test_*.py)"], [("Write", "test_a.py"), ("Write", "d/test_b.py")], [("Write", "a_test.py")]),
    (["Edit(x.py)"], [("Edit", "x.py")], [("Edit", "x.md")]),
    (["Write(*.md)", "Edit(*.py)"], [("Write", "d/e.md"), ("Edit", "x.py")], [("Write", "a.py"), ("Edit", "x.md")]),
    (["Read"], [], [("Write", "a.py"), ("Edit", "x.py")]),
    (["Edit(docs/**)"], [], [("Edit", "x.py")]),  # a path pattern gives no rule, so it refuses rather than guesses
])
def test_a_role_edits_what_its_list_names_and_asks_nobody_for_more(place, allowed, may, may_not):
    for name in ("x.py", "x.md"):
        (place.work / name).write_text(INSIDE)
    calls: list[Call] = [("Read", {"file_path": str(place.work / name)}) for name in ("x.py", "x.md")]
    calls += [(write if tool == "Write" else change)(place.work / name) for tool, name in may_not + may]

    api = run(place, calls, allowed_tools=allowed)  # `run` fails on a permission question to a person

    errors = [api.results[i][1] for i in range(2, len(calls))]
    assert errors == [True] * len(may_not) + [False] * len(may), api.results
    assert all(NEW in (place.work / name).read_text() for _, name in may)


# Keeps the folders of the worktree changing until `stop` exists.
SWAP = """import ctypes, os, time
libc = ctypes.CDLL(None, use_errno=True)
end, n = time.monotonic() + 150, 0  # past the time limit of a test: the loop runs as long as calls do
while not os.path.exists("stop") and time.monotonic() < end:
    for _ in range(50):
        if libc.renameat2(-100, b"d", -100, b"link", 2):
            raise OSError(ctypes.get_errno(), "renameat2")
        n += 1
        time.sleep(0.002)  # slower changes let enough calls through, faster ones refuse nearly all
    with open("swaps.tmp", "w") as out:
        out.write(str(n))
    os.replace("swaps.tmp", "swaps")
"""


@pytest.fixture
def disk_place(bare_place) -> Iterator[Place]:
    """Outside /dev: the temp folder of a test run is usually in /dev/shm, where the Bash sandbox lets nothing write."""
    with tempfile.TemporaryDirectory(dir="/tmp") as top:
        yield Place(Path(top))


def test_nothing_is_written_outside_while_the_files_change(disk_place):
    """With the Bash sandbox on: the loop that changes the folder is a background command of the agent itself."""
    place = disk_place
    work = place.work
    (work / "swap.py").write_text(SWAP)
    edited = [f"e{i}.txt" for i in range(20)]
    for name in edited:
        (work / "d" / name).write_text(INSIDE)
        (place.out / name).write_text(INSIDE)
    before = outside_files(place)
    calls: list[Call] = [("Read", {"file_path": str(work / "d" / name)}) for name in edited]
    calls.append(("Bash", {"command": "/usr/bin/python3 -I swap.py", "run_in_background": True, "description": "x"}))
    first = len(calls)
    calls += [write(work / "d" / f"w{i}.txt") for i in range(200)]
    calls += [change(work / "d" / name) for name in edited]

    def one_more(results: Results) -> dict[str, Any]:
        """How many calls get through depends on the speed of the machine: write on until enough of both were seen."""
        raced = [error for i, (_, error) in results.items() if i >= first]
        if (raced.count(False) < 30 or True not in raced) and len(raced) < 1000:
            calls.append(("Write", one_more))
        else:
            calls.append(("Bash", {"command": "cat swaps; touch stop", "description": "x"}))
        return write(work / "d" / f"m{len(calls)}.txt")[1]

    calls.append(("Write", one_more))

    api = run(place, calls, allowed_tools=["Read", "Edit", "Write", "Bash"], disallowed_tools=[])

    assert outside_files(place) == before
    last = len(calls) - 1
    text, error = api.results[last]
    assert not error and int(text.split()[0]) > 100, (api.results[first - 1], text)  # the loop did change the folder
    errors = [api.results[i][1] for i in range(first, last)]
    assert errors.count(True) >= 1 and errors.count(False) >= 30, (errors.count(True), errors.count(False))
    assert OUTSIDE not in text


# Names a real project has, among them ones that are patterns when they stand in a rule.
ORDINARY = ["app/[id]/page.tsx", "app/(group)/x.ts", "docs/a name with a space.md", "src/{a,b}/*?.ts"]


def test_ordinary_names_inside_are_written_and_edited(disk_place, monkeypatch):
    """With the Bash sandbox on, as a build role runs: files that exist, new files in new folders, and a folder the
    agent has just made with Bash."""
    place = disk_place
    work = place.work
    for name in ORDINARY:
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(INSIDE)
    new = ["new/[slug]/(a b)/page.tsx", "new/deeper/than/before.py"]
    made = ["made/[id]/old.txt", "made/[id]/new.txt"]
    calls: list[Call] = [("Read", {"file_path": str(work / name)}) for name in ORDINARY]
    calls += [change(work / name) for name in ORDINARY] + [write(work / name) for name in new]
    calls += [("Bash", {"command": f"mkdir -p 'made/[id]' && printf {INSIDE} > '{made[0]}'", "description": "x"}),
              ("Read", {"file_path": str(work / made[0])}), change(work / made[0]), write(work / made[1])]

    api = run(place, calls, allowed_tools=["Read", "Edit", "Write", "Bash"], disallowed_tools=[])

    assert [api.results[i] for i in range(len(calls)) if api.results[i][1]] == []
    assert [name for name in ORDINARY + new + made if (work / name).read_text() != NEW] == []


def test_a_role_with_the_notebook_tool_edits_a_notebook(place):
    book, outside = place.work / "a b.ipynb", place.out / "c.ipynb"
    empty = '{"cells": [], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}'
    for path in (book, outside):
        path.write_text(empty)
    (place.work / "o.ipynb").symlink_to(outside)

    def insert(path) -> Call:
        return "NotebookEdit", {"notebook_path": str(path), "new_source": NEW, "cell_type": "code", "edit_mode": "insert"}

    calls: list[Call] = [("Read", {"file_path": str(book)}), insert(book), insert(outside),
                         insert(place.work / "o.ipynb")]

    api = run(place, calls, allowed_tools=["Read", "NotebookEdit"])

    assert [api.results[i][1] for i in (1, 2, 3)] == [False, True, True], api.results
    assert NEW in book.read_text() and outside.read_text() == empty


def test_a_refusal_by_the_role_says_whether_the_tool_or_the_file_is_the_reason(place):
    (place.work / "x.py").write_text(INSIDE)
    calls: list[Call] = [("Read", {"file_path": str(place.work / "x.py")}), write(place.work / "c.txt"),
                         change(place.work / "x.py")]

    api = run(place, calls, allowed_tools=["Read", "Write(*.py)"])

    assert "c.txt: your role's Write tool does not cover it" in api.results[1][0], api.results
    assert "x.py: your role does not have the Edit tool" in api.results[2][0], api.results


def test_a_role_that_may_edit_keeps_its_read_deny_list(place):
    secret = place.work / ".env"
    secret.write_text(OUTSIDE)

    api = run(place, [("Read", {"file_path": str(secret)})], allowed_tools=["Read", "Edit"], deny_read=(str(secret),))

    text, error = api.results[0]
    assert error and OUTSIDE not in text, api.results
