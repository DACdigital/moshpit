"""Every git call of push.py runs with GIT_DIR and GIT_COMMON_DIR pinned to the project repo's own `.git`, a real
directory by lstat with no `commondir` file. The repo's `.git` file, symlink and commondir are written by an agent, so
git never follows them: a repo that is not in that shape is refused, and another repo is never pushed."""

import os
import shutil
import subprocess

import pytest

from moshpit.integrations import push
from tests.conftest import run_git
from tests.test_push import Bus, env  # noqa: F401  (fixture)
from tests.test_push_task import contained, go, sx, task_commit  # noqa: F401  (fixtures and helpers)

MISMATCH = "git does not resolve the repo to its own git directory"


def other_repo(sx):
    """A repo the agent must not push from: same origin, its own task/T-1 commit (FAKE content)."""
    o = sx.dir / "other"
    o.mkdir()
    run_git(o, "init", "-q", "-b", "main")
    run_git(o, "remote", "add", "origin", run_git(sx.repo, "remote", "get-url", "--push", "origin"))
    (o / "secret.txt").write_text("FAKE-SECRET\n")
    run_git(o, "add", ".")
    run_git(o, "commit", "-q", "-m", "other")
    run_git(o, "branch", "task/T-1")
    return o, run_git(o, "rev-parse", "task/T-1")


def refused_and_nothing_pushed(sx, out):
    contained(sx, out)
    assert out["reason"] == MISMATCH


def test_a_dotgit_file_naming_another_repo_is_refused(sx):
    task_commit(sx)
    o, _ = other_repo(sx)
    shutil.move(str(sx.repo / ".git"), str(sx.dir / "moved.git"))
    (sx.repo / ".git").write_text(f"gitdir: {o / '.git'}\n")
    refused_and_nothing_pushed(sx, go(sx))


def test_a_dotgit_symlink_to_another_repo_is_refused(sx):
    task_commit(sx)
    o, _ = other_repo(sx)
    shutil.move(str(sx.repo / ".git"), str(sx.dir / "moved.git"))
    os.symlink(o / ".git", sx.repo / ".git")
    refused_and_nothing_pushed(sx, go(sx))


def test_a_symlink_to_the_repos_own_git_dir_is_refused_too(sx):
    task_commit(sx)
    shutil.move(str(sx.repo / ".git"), str(sx.dir / "moved.git"))
    os.symlink(sx.dir / "moved.git", sx.repo / ".git")
    refused_and_nothing_pushed(sx, go(sx))


def test_a_commondir_file_in_the_git_dir_is_refused(sx):
    task_commit(sx)
    o, _ = other_repo(sx)
    (sx.repo / ".git" / "commondir").write_text(str(o / ".git") + "\n")
    refused_and_nothing_pushed(sx, go(sx))


def test_a_dotgit_file_naming_a_made_up_worktree_dir_is_refused(sx):
    task_commit(sx)
    o, _ = other_repo(sx)
    shutil.move(str(sx.repo / ".git"), str(sx.dir / "moved.git"))
    wd = sx.dir / "wtdir"
    wd.mkdir()
    (wd / "commondir").write_text(str(o / ".git") + "\n")
    (wd / "HEAD").write_text("ref: refs/heads/main\n")
    (wd / "gitdir").write_text(str(sx.repo / ".git") + "\n")
    (sx.repo / ".git").write_text(f"gitdir: {wd}\n")
    refused_and_nothing_pushed(sx, go(sx))


def test_a_linked_worktree_is_not_a_project_repo(sx):
    task_commit(sx)
    run_git(sx.repo, "branch", "other")
    wt = sx.dir / "wt"
    run_git(sx.repo, "worktree", "add", "-q", str(wt), "other")
    assert push._repo_problem(wt, run_git(sx.repo, "remote", "get-url", "--push", "origin"),
                              push._env({"key": "~/.ssh/FAKE"})) == MISMATCH


@pytest.mark.parametrize("var", ["GIT_DIR", "GIT_COMMON_DIR"])
def test_a_git_dir_variable_of_the_moshpit_env_naming_another_repo_does_not_redirect_the_push(sx, monkeypatch, var):
    sha = task_commit(sx)
    o, osha = other_repo(sx)
    with monkeypatch.context() as m:  # the variable is set for the push only, not for the test's own git calls
        m.setenv(var, str(o / ".git"))
        out = go(sx)
    assert out["outcome"] == "ok", out
    assert run_git(sx.bare, "rev-parse", "task/T-1") == sha != osha


def test_git_on_a_dir_without_dotgit_inside_another_repo_does_not_find_that_repo(sx):
    parent = sx.dir / "outer"
    parent.mkdir()
    run_git(parent, "init", "-q", "-b", "main")
    inner = parent / "inner"
    inner.mkdir()
    with pytest.raises(push.PushRefused):
        push._git(inner, "rev-parse", "--git-dir")


def test_every_git_call_is_pinned_and_the_other_git_location_variables_are_cleared(sx, monkeypatch):
    seen = []
    real = subprocess.run

    def spy(argv, **kw):
        seen.append(kw["env"])
        return real(argv, **kw)

    task_commit(sx)
    monkeypatch.setattr(push.subprocess, "run", spy)
    for var in ("GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM",
                "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_DIR"):
        monkeypatch.setenv(var, str(sx.dir / "elsewhere"))
    go(sx)
    git_dir = os.path.realpath(sx.repo / ".git")
    assert seen
    for e in seen:
        assert e["GIT_DIR"] == e["GIT_COMMON_DIR"] == git_dir
        for var in ("GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM",
                    "GIT_WORK_TREE"):
            assert var not in e
