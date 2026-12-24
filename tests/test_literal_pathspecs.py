"""Every git call that takes an agent or user path treats it literally: `a*` is the one file of that name and never a
pattern that also matches its twin `ab`. One table, run through every call site:

  commit_paths (add, diff --cached, commit, the reset after a failed commit), restore_file, the roadmap _restore,
  and spec_diff (status, diff HEAD, log, diff sha sha, show).

Each name has a twin that a glob would also match. The twin must stay untouched and unreported.
"""

import os
from pathlib import Path

import pytest

from moshpit import privacy
from moshpit.flow import gitio, plan, roadmap_view
from moshpit.gates.errors import GateError
from tests.conftest import run_git

# (name, twin the glob or magic reading of name would also reach). A directory name holds one file, `f`.
NAMES = [
    pytest.param("a*", "ab", id="star"),
    pytest.param("q?", "qz", id="question"),
    pytest.param("c[ab]", "ca", id="bracket"),
    pytest.param("-x", "x", id="dash"),
    pytest.param(":y", "y", id="colon"),
    pytest.param("!n", "n", id="bang"),
    pytest.param("plain", "plain2", id="plain"),
]
DIRS = [pytest.param("d*", "dx", id="dir-star"), pytest.param("dir", "dir2", id="dir-plain")]


def _put(repo: Path, rel: str, text: str) -> None:
    f = repo / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)


def _commit_all(repo: Path, msg: str) -> None:
    run_git(repo, "add", "-A")
    run_git(repo, "commit", "-q", "-m", msg)


def _staged(repo: Path) -> list[str]:
    return [p for p in run_git(repo, "diff", "--cached", "--name-only", "-z").split("\0") if p]


def _dirty(repo: Path) -> set[str]:
    """Tracked paths that differ in the working tree from the index (changed and not staged)."""
    return {p for p in run_git(repo, "diff", "--name-only", "-z").split("\0") if p}


def _is_dir(name: str, twin: str) -> bool:
    return (name, twin) in [(d.values[0], d.values[1]) for d in DIRS]


def _files(repo: Path, name: str, twin: str, *, is_dir: bool) -> tuple[str, str]:
    return (f"{name}/f", f"{twin}/f") if is_dir else (name, twin)


def test_git_env_sets_literal_pathspecs():
    assert privacy.git_env({"PATH": "/bin"})["GIT_LITERAL_PATHSPECS"] == "1"
    assert privacy.git_env({"GIT_LITERAL_PATHSPECS": "0"})["GIT_LITERAL_PATHSPECS"] == "1"
    assert privacy.git_env()["GIT_LITERAL_PATHSPECS"] == "1"


@pytest.mark.parametrize("name,twin", NAMES + DIRS)
def test_commit_paths_commits_only_that_path(repo, name, twin):
    fn, ft = _files(repo, name, twin, is_dir=_is_dir(name, twin))
    _put(repo, fn, "name-1\n")
    _put(repo, ft, "twin-1\n")
    _commit_all(repo, "base")
    _put(repo, fn, "name-2\n")
    _put(repo, ft, "twin-2\n")
    sha = gitio.commit_paths(repo, [name], "note")
    assert sha
    changed = run_git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", sha).split("\0")
    assert [c for c in changed if c] == [fn]
    assert run_git(repo, "show", f"{sha}:{ft}").strip() == "twin-1"  # the twin was not committed
    assert _dirty(repo) == {ft}  # and its change stays in the working tree, not staged
    assert _staged(repo) == []


@pytest.mark.parametrize("name,twin", NAMES + DIRS)
def test_commit_paths_with_nothing_to_commit_is_none_even_when_the_twin_is_staged(repo, name, twin):
    """diff --cached must look at the path only: a staged twin (or any other staged file) is not a change of `name`."""
    fn, ft = _files(repo, name, twin, is_dir=_is_dir(name, twin))
    _put(repo, fn, "name-1\n")
    _put(repo, ft, "twin-1\n")
    _commit_all(repo, "base")
    _put(repo, ft, "twin-2\n")
    run_git(repo, "add", "-A")
    before = run_git(repo, "rev-parse", "HEAD")
    assert gitio.commit_paths(repo, [name], "note") is None
    assert run_git(repo, "rev-parse", "HEAD") == before
    assert _staged(repo) == [ft]  # the twin is still staged: nothing of ours touched it


@pytest.mark.usefixtures("repo_hooks_run")
@pytest.mark.parametrize("name,twin", NAMES + DIRS)
def test_failed_commit_leaves_nothing_of_ours_staged_and_the_twin_alone(repo, name, twin):
    fn, ft = _files(repo, name, twin, is_dir=_is_dir(name, twin))
    _put(repo, fn, "name-1\n")
    _put(repo, ft, "twin-1\n")
    _commit_all(repo, "base")
    _put(repo, fn, "name-2\n")
    _put(repo, ft, "twin-2\n")
    run_git(repo, "add", "-A", "--", f":(literal){ft}")  # stage the twin only
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(GateError):
        gitio.commit_paths(repo, [name], "note")
    assert _staged(repo) == [ft]  # our path is unstaged again; the twin's own staging is not ours to undo
    assert (repo / fn).read_text() == "name-2\n"  # the working file keeps its change


@pytest.mark.usefixtures("repo_hooks_run")
@pytest.mark.parametrize("name,twin", NAMES)
def test_failed_commit_with_nothing_else_staged_leaves_nothing_staged(repo, name, twin):
    _put(repo, name, "name-1\n")
    _commit_all(repo, "base")
    _put(repo, name, "name-2\n")
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(GateError):
        gitio.commit_paths(repo, [name], "note")
    assert _staged(repo) == []


@pytest.mark.parametrize("name,twin", NAMES)
@pytest.mark.parametrize("which", ["restore_file", "roadmap_restore"])
def test_restore_unstages_only_that_file(repo, name, twin, which):
    _put(repo, name, "name-1\n")
    _put(repo, twin, "twin-1\n")
    _commit_all(repo, "base")
    old = gitio.snapshot(repo, name)
    _put(repo, name, "name-2\n")
    _put(repo, twin, "twin-2\n")
    run_git(repo, "add", "-A")
    if which == "restore_file":
        assert gitio.restore_file(repo, name, old) is True
    else:
        assert roadmap_view._restore(repo, [name], {repo / name: old}, None) is True
    assert (repo / name).read_text() == "name-1\n"
    assert _staged(repo) == [twin]  # the twin is still staged ...
    assert (repo / twin).read_text() == "twin-2\n"  # ... and still holds its change


@pytest.mark.parametrize("name,twin", NAMES + DIRS)
class TestSpecDiff:
    def _setup(self, repo, name, twin):
        return _files(repo, name, twin, is_dir=_is_dir(name, twin))

    def test_uncommitted_change_shows_only_that_path(self, repo, name, twin):
        fn, ft = self._setup(repo, name, twin)
        _put(repo, fn, "name-1\n")
        _put(repo, ft, "twin-1\n")
        _commit_all(repo, "base")
        _put(repo, fn, "name-2\n")
        _put(repo, ft, "twin-2\n")
        out = plan.spec_diff(repo, name)
        assert "name-2" in out and "twin" not in out

    def test_clean_path_with_a_dirty_twin_is_not_reported_as_changed(self, repo, name, twin):
        fn, ft = self._setup(repo, name, twin)
        _put(repo, fn, "name-1\n")
        _put(repo, ft, "twin-1\n")
        _commit_all(repo, "base")
        _put(repo, ft, "twin-2\n")  # only the twin changes
        out = plan.spec_diff(repo, name)
        assert "twin" not in out  # status must not see the twin's change as the path's

    def test_two_commits_diff_only_that_path(self, repo, name, twin):
        fn, ft = self._setup(repo, name, twin)
        _put(repo, fn, "name-1\n")
        _put(repo, ft, "twin-1\n")
        _commit_all(repo, "c1")
        _put(repo, fn, "name-2\n")
        _put(repo, ft, "twin-2\n")
        _commit_all(repo, "c2")
        _put(repo, ft, "twin-3\n")  # a later commit of the twin alone
        _commit_all(repo, "c3")
        out = plan.spec_diff(repo, name)
        assert "-name-1" in out and "+name-2" in out and "twin" not in out

    def test_single_commit_shows_only_that_path(self, repo, name, twin):
        fn, ft = self._setup(repo, name, twin)
        _put(repo, ft, "twin-1\n")
        _commit_all(repo, "c1")
        _put(repo, fn, "name-1\n")
        _commit_all(repo, "c2")
        _put(repo, ft, "twin-2\n")
        _commit_all(repo, "c3")
        out = plan.spec_diff(repo, name)
        assert "name-1" in out and "twin" not in out


def test_without_the_variable_a_glob_name_would_match_its_twin(repo, monkeypatch):
    """Guards the table: the setup must really be one a glob reads wrongly."""
    monkeypatch.delenv("GIT_LITERAL_PATHSPECS", raising=False)
    _put(repo, "a*", "1\n")
    _put(repo, "ab", "1\n")
    _commit_all(repo, "base")
    _put(repo, "ab", "2\n")
    assert "ab" in run_git(repo, "status", "--porcelain", "--", "a*")
    assert os.environ.get("GIT_LITERAL_PATHSPECS") is None
