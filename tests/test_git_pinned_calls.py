"""moshpit's own git calls in the files of the sandbox work pin GIT_DIR and GIT_COMMON_DIR and turn off fsmonitor and
hooks, so a git config an agent managed to change does not run a program on the host. FAKE programs only: each one
touches a marker file. (The sweep of every other git call is a separate item.)"""

import ast
import stat
import subprocess
from pathlib import Path

import pytest

from moshpit import gitsafe
from moshpit.flow import acceptance, checks  # noqa: F401  (imported: the guard below reads their source)
from moshpit.worktree import WorktreeManager
from tests.conftest import init_repo, run_git

SRC = Path(__file__).resolve().parent.parent / "src" / "moshpit"
COVERED = ["worktree.py", "flow/checks.py", "flow/acceptance.py"]


@pytest.fixture
def planted(tmp_path):
    """A repo and a linked worktree, with a FAKE fsmonitor and a FAKE hooksPath hook planted from the host in every
    place an agent could have put them: the shared config, the worktree config, and a rewritten commondir."""
    repo = init_repo(tmp_path / "proj")
    wt = tmp_path / "wt"
    run_git(repo, "worktree", "add", "-q", "-b", "task/T-1", str(wt), "main")
    gitdir = repo / ".git" / "worktrees" / "wt"
    marker = tmp_path / "ran"
    prog = tmp_path / "prog.sh"
    prog.write_text(f"#!/bin/sh\ntouch '{marker}.$$'\n")
    prog.chmod(prog.stat().st_mode | stat.S_IXUSR)
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    for h in ("pre-commit", "post-merge", "post-checkout", "pre-merge-commit", "commit-msg"):
        (hooks / h).write_text(f"#!/bin/sh\ntouch '{marker}.$$'\n")
        (hooks / h).chmod(0o755)
    evil = tmp_path / "evil-git"
    subprocess.run(["cp", "-r", str(repo / ".git"), str(evil)], check=True)
    for cfg in (repo / ".git" / "config", evil / "config"):
        with cfg.open("a") as f:
            f.write(f"[core]\n\tfsmonitor = {prog}\n\thooksPath = {hooks}\n[extensions]\n\tworktreeConfig = true\n")
    (gitdir / "config.worktree").write_text(f"[core]\n\tfsmonitor = {prog}\n\thooksPath = {hooks}\n")
    (gitdir / "commondir").write_text(f"{evil}\n")
    return repo, wt, marker


def _ran(marker):
    return list(marker.parent.glob(marker.name + ".*"))


def test_control_a_plain_git_call_runs_the_planted_program(planted):
    repo, wt, marker = planted
    subprocess.run(["git", "-C", str(wt), "status", "--porcelain"], capture_output=True)
    assert _ran(marker)


def test_the_pinned_call_ignores_every_plant(planted):
    repo, wt, marker = planted
    gitsafe.run(repo, "status", "--porcelain", cwd=wt)
    gitsafe.run(repo, "rev-parse", "HEAD", cwd=wt)
    gitsafe.run(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-m", "x", cwd=wt)
    assert not _ran(marker)


def test_the_pin_names_the_registered_git_dir_not_the_one_the_worktree_file_says(planted):
    repo, wt, marker = planted
    (wt / ".git").write_text(f"gitdir: {marker.parent / 'evil-git'}/worktrees/wt\n")
    args, env = gitsafe.pinned(repo, wt)
    assert env["GIT_DIR"] == str(repo / ".git" / "worktrees" / "wt")
    assert env["GIT_COMMON_DIR"] == str(repo / ".git")
    assert args[:4] == ["-c", "core.fsmonitor=", "-c", "core.hooksPath=/dev/null"]


def test_an_unregistered_worktree_is_refused(planted, tmp_path):
    repo, wt, marker = planted
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(ValueError):
        gitsafe.pinned(repo, other)


def test_a_registry_entry_that_links_to_another_repos_git_dir_is_refused(planted, tmp_path):
    """A `worktrees/<id>` of the project that is a symlink to another repo's worktree git dir, whose `gitdir` file
    points back at a dir the project does not list: pinned git must not run there with that git dir."""
    repo, wt, marker = planted
    stray = tmp_path / "stray"
    stray.mkdir()
    other = init_repo(tmp_path / "foreign")
    run_git(other, "worktree", "add", "-q", "-b", "x", str(tmp_path / "foreign-wt"), "main")
    foreign = other / ".git" / "worktrees" / "foreign-wt"
    (foreign / "gitdir").write_text(f"{stray / '.git'}\n")
    (repo / ".git" / "worktrees" / "evil").symlink_to(foreign)
    with pytest.raises(ValueError):
        gitsafe.pinned(repo, stray)


def test_a_registry_dir_that_links_to_another_repos_registry_is_refused(planted, tmp_path):
    """The project's whole `worktrees` dir is a symlink to another repo's, where a `gitdir` file points back at a dir
    the project does not list: pinned git must not run there with that repo's git dir."""
    repo, wt, marker = planted
    stray = tmp_path / "stray"
    stray.mkdir()
    other = init_repo(tmp_path / "foreign")
    run_git(other, "worktree", "add", "-q", "-b", "x", str(tmp_path / "foreign-wt"), "main")
    (other / ".git" / "worktrees" / "foreign-wt" / "gitdir").write_text(f"{stray / '.git'}\n")
    registry = repo / ".git" / "worktrees"
    registry.rename(repo / ".git" / "worktrees-was")
    registry.symlink_to(other / ".git" / "worktrees")
    with pytest.raises(ValueError):
        gitsafe.pinned(repo, stray)


def test_the_worktree_manager_calls_are_pinned(planted):
    repo, wt, marker = planted
    mgr = WorktreeManager(repo, wt.parent / ".wts", "main", None)
    mgr.list()
    assert not _ran(marker)


def test_protected_files_is_pinned(planted):
    repo, wt, marker = planted
    acceptance.protected_files(str(repo), "main", "task/T-1")
    assert not _ran(marker)


def _git_calls(path: Path):
    """The lines of every call whose argument list starts with the string "git" (a literal git subprocess)."""
    tree = ast.parse(path.read_text())
    return [n.lineno for n in ast.walk(tree) if isinstance(n, ast.List) and n.elts
            and isinstance(n.elts[0], ast.Constant) and n.elts[0].value == "git"]


@pytest.mark.parametrize("rel", COVERED)
def test_the_covered_files_start_git_only_through_gitsafe(rel):
    assert _git_calls(SRC / rel) == [], f"{rel}: use gitsafe.run, not a literal git argv"


UNPINNED_HELPERS = {"head", "git", "branch_sha"}  # moshpit.flow.gitio: `git -C <dir>` with no pinned git dir


def _gitio_uses(source: str) -> list[int]:
    """Lines that import or reach one of the unpinned gitio helpers: `from ...gitio import head`, `gitio.head(...)`,
    `import moshpit.flow.gitio as g` followed by `g.head(...)`, or `from moshpit.flow import gitio` and its use."""
    tree = ast.parse(source)
    mods = {"gitio"}
    lines = []
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom):
            if (n.module or "").endswith("gitio") and any(a.name in UNPINNED_HELPERS for a in n.names):
                lines.append(n.lineno)
            for a in n.names:
                if a.name == "gitio":
                    mods.add(a.asname or a.name)
        elif isinstance(n, ast.Import):
            for a in n.names:
                if a.name.endswith("gitio"):
                    mods.add(a.asname or a.name.split(".")[-1])
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in mods \
                and n.attr in UNPINNED_HELPERS:
            lines.append(n.lineno)
    return sorted(set(lines))


@pytest.mark.parametrize("rel", COVERED)
def test_the_covered_files_use_no_unpinned_gitio_helper(rel):
    assert _gitio_uses((SRC / rel).read_text()) == [], f"{rel}: gitio.head/git/branch_sha start an unpinned git"


@pytest.mark.parametrize("code", [
    "from moshpit.flow.gitio import head\n",
    "from moshpit.flow.gitio import branch_sha, commit_paths\n",
    "from moshpit.flow.gitio import git as g\n",
    "from moshpit.flow import gitio\nx = gitio.head(wt)\n",
    "from moshpit.flow import gitio as gi\nx = gi.branch_sha(r, b)\n",
    "import moshpit.flow.gitio as gi\nx = gi.git(r, 'x')\n",
])
def test_the_gitio_guard_catches_its_patterns(code):
    assert _gitio_uses(code)


def test_the_gitio_guard_lets_the_pinned_calls_and_other_helpers_through():
    assert _gitio_uses("from moshpit.flow.gitio import commit_paths\nfrom moshpit import gitsafe\n"
                       "gitsafe.run(r, 'x')\n") == []
