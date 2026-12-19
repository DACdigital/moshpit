"""The push guard reads the repo's config only when git resolves the repo to its own git dir, and refuses a config
that lists nothing. A repo git ignores (a v0 repo with extensions.refstorage on git 2.45+) lists nothing, and an
enclosing repo is found when the task repo has lost its .git."""

import os
import re
import shutil
import subprocess

from moshpit.integrations import push
from tests.conftest import run_git
from tests.test_push import Bus, env  # noqa: F401  (fixture)
from tests.test_push_task import contained, go, rows, sx, task_commit  # noqa: F401  (fixtures and helpers)

KEY = {"key": "~/.ssh/FAKE"}


def set_refstorage(repo, value):
    """Set extensions.refstorage so that git reads the repo. Git 2.45+ ignores a version-0 repo that has the key (its
    config then lists nothing), so there, and only there, the repo is made version 1. Plain `--file` writes, as `git
    config` itself fails on an ignored repo."""
    cfg = str(repo / ".git" / "config")
    run_git(repo, "config", "--file", cfg, "extensions.refstorage", value)
    probe = subprocess.run(["git", "-C", str(repo), "config", "--list"], capture_output=True, text=True,
                           env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"})
    if probe.returncode != 0 or not probe.stdout.strip():
        run_git(repo, "config", "--file", cfg, "core.repositoryformatversion", "1")
UNREADABLE = "the repo config cannot be read"
NOT_ALLOWED = "the repo config has a key or value that is not allowed"
MISMATCH = "git does not resolve the repo to its own git directory"


def git_version():
    """The (major, minor) of the git on PATH, read from `git --version`."""
    out = subprocess.run(["git", "--version"], capture_output=True, text=True, check=True).stdout
    match = re.search(r"git version (\d+)\.(\d+)", out)
    assert match, out
    return int(match.group(1)), int(match.group(2))


def test_git_that_ignores_a_v0_repo_with_refstorage_gets_no_push(sx):
    """On every git the gate refuses this repo. Git 2.45+ ignores a version-0 repo whose config has
    extensions.refstorage: `git config --list` then lists nothing, and the gate refuses it as unreadable. Before
    2.45 git still reads the repo, and the gate refuses its core.fsmonitor key. Written with plain file writes, as
    `git config` cannot."""
    task_commit(sx)
    with open(sx.repo / ".git" / "config", "a") as f:
        f.write("[extensions]\n\trefstorage = files\n[core]\n\tfsmonitor = /tmp/FAKE-hook\n")
    problem = push._config_problem(sx.repo, push._env(KEY))
    if git_version() >= (2, 45):
        assert problem == UNREADABLE
    else:
        assert (problem or "").startswith(NOT_ALLOWED)
    out = go(sx)
    contained(sx, out)
    assert rows(sx)


def test_an_empty_config_list_with_exit_0_is_refused(sx, monkeypatch):
    """Whatever the git version: a real repo always lists core.repositoryformatversion, so an empty list is no list."""

    class Empty:
        returncode, stdout, stderr = 0, "", ""

    real = push._git
    monkeypatch.setattr(push, "_git", lambda r, *a, env=None: Empty() if a[:2] == ("config", "--list") else real(r, *a, env=env))
    assert push._config_problem(sx.repo, push._env(KEY)) == UNREADABLE
    task_commit(sx)
    out = go(sx)
    contained(sx, out)
    assert out["reason"] == UNREADABLE


def test_a_repo_that_lost_its_git_dir_inside_a_repo_is_not_pushed_through_the_parent(sx):
    """The task repo's .git is gone; the temp parent is a repo with the same origin and a task branch. Git would find
    the parent and push its branch."""
    parent = sx.dir / "outer"
    parent.mkdir()
    run_git(parent, "init", "-q", "-b", "main")
    run_git(parent, "remote", "add", "origin", push_url_of(sx))
    (parent / "f.txt").write_text("FAKE\n")
    run_git(parent, "add", "f.txt")
    run_git(parent, "commit", "-q", "-m", "outer")
    run_git(parent, "branch", "task/T-1")
    inner = parent / "inner"
    shutil.move(str(sx.repo), str(inner))
    shutil.rmtree(inner / ".git")
    sx.project["repo_path"] = str(inner)
    out = go(sx)
    contained(sx, out)
    assert out["reason"] == MISMATCH  # the git-dir category, not a config or URL one: the order is pinned
    assert run_git(parent, "rev-parse", "--verify", "task/T-1")  # the parent was a valid target


def push_url_of(sx):
    return run_git(sx.repo, "remote", "get-url", "--push", "origin")


def test_the_mismatch_reason_has_no_path(sx):
    remote = push_url_of(sx)
    (sx.repo / ".git" / "commondir").write_text("../elsewhere\n")
    problem = push._repo_problem(sx.repo, remote, push._env(KEY))
    assert problem == MISMATCH
    assert str(sx.dir) not in problem
