"""core.worktree is refused outright, whatever its value and wherever it is set (config, config.worktree, an include).
A repo that points its work tree at another directory could make git touch that directory."""

import os

import pytest

from moshpit.integrations import push
from tests.conftest import run_git
from tests.test_push import Bus, env  # noqa: F401  (fixture)
from tests.test_push_task import contained, go, sx, task_commit  # noqa: F401  (fixtures and helpers)

KEY = {"key": "~/.ssh/FAKE"}


def snapshot(path):
    """Every file under `path` (the .git directory too) with its size and mtime."""
    out = []
    for root, _dirs, files in os.walk(path):
        for name in files:
            p = os.path.join(root, name)
            st = os.stat(p)
            out.append((os.path.relpath(p, path), st.st_size, st.st_mtime_ns))
    return sorted(out)


@pytest.fixture
def other(sx):
    """Another repo, with a commit and an untracked file, that a bad core.worktree could point at."""
    repo = sx.dir / "other"
    run_git(sx.dir, "init", "-q", "-b", "main", str(repo))
    (repo / "keep.txt").write_text("FAKE content\n")
    run_git(repo, "add", "keep.txt")
    run_git(repo, "commit", "-q", "-m", "other")
    (repo / "untracked.txt").write_text("FAKE untracked\n")
    return repo


def set_in_config(sx, target):
    run_git(sx.repo, "config", "core.worktree", str(target))


def set_in_worktree_config(sx, target):
    run_git(sx.repo, "config", "extensions.worktreeConfig", "true")
    run_git(sx.repo, "config", "--worktree", "core.worktree", str(target))


def set_in_include(sx, target):
    inc = sx.dir / "inc.cfg"
    inc.write_text(f"[core]\n\tworktree = {target}\n")
    run_git(sx.repo, "config", "include.path", str(inc))


PLACES = [set_in_config, set_in_worktree_config, set_in_include]


@pytest.mark.parametrize("place", PLACES, ids=lambda p: p.__name__)
def test_core_worktree_pointing_at_another_repo_is_refused_and_that_repo_is_untouched(sx, other, place):
    task_commit(sx)
    before = snapshot(other)
    place(sx, other)
    problem = push._config_problem(sx.repo, push._env(KEY))
    assert problem is not None and "not allowed" in problem, problem
    assert "core.* key, id " in problem or "include.* key, id " in problem  # an include.path key is refused itself
    assert str(other) not in problem
    out = go(sx)
    contained(sx, out)
    assert str(other) not in out["reason"]
    assert snapshot(other) == before


@pytest.mark.parametrize("place", PLACES, ids=lambda p: p.__name__)
def test_core_worktree_pointing_at_the_repo_itself_is_refused(sx, place):
    task_commit(sx)
    place(sx, sx.repo)
    problem = push._config_problem(sx.repo, push._env(KEY))
    assert problem is not None and "not allowed" in problem, problem
    assert str(sx.repo) not in problem
    contained(sx, go(sx))


def test_core_worktree_with_a_relative_value_is_refused(sx):
    set_in_config(sx, "..")
    problem = push._config_problem(sx.repo, push._env(KEY))
    assert problem is not None and "not allowed" in problem, problem
