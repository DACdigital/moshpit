"""scripts/check-git-config.sh: a repo's shared .git/config holds no identity and no unexpected keys."""
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check-git-config.sh"


def run(repo):
    return subprocess.run(["bash", str(SCRIPT), str(repo)], capture_output=True, text=True)


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)


@pytest.fixture
def fresh(tmp_path):
    r = tmp_path / "r"
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    return r


def test_a_fresh_repo_passes(fresh):
    r = run(fresh)
    assert r.returncode == 0, r.stdout + r.stderr


def test_a_clone_with_branch_tracking_and_a_remote_passes(tmp_path, fresh):
    git(fresh, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "m")
    clone = tmp_path / "c"
    subprocess.run(["git", "clone", "-q", str(fresh), str(clone)], check=True)
    git(clone, "branch", "--track", "topic", "origin/main")
    git(clone, "config", "extensions.worktreeConfig", "true")
    r = run(clone)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.parametrize("key,value", [("user.name", "x"), ("user.email", "x@x"), ("alias.st", "status"),
                                       ("credential.helper", "store")])
def test_an_identity_or_unknown_key_fails_and_is_named(fresh, key, value):
    git(fresh, "config", key, value)
    r = run(fresh)
    assert r.returncode == 1
    assert key in r.stdout


def test_a_worktree_is_checked_through_the_common_dir(tmp_path, fresh):
    git(fresh, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "m")
    wt = tmp_path / "wt"
    git(fresh, "worktree", "add", "-q", "-b", "task", str(wt))
    git(fresh, "config", "user.name", "x")
    r = run(wt)
    assert r.returncode == 1 and "user.name" in r.stdout


def test_not_a_repo_is_an_error_not_a_pass(tmp_path):
    r = run(tmp_path)
    assert r.returncode == 2
