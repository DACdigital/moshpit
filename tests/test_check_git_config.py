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


def test_gc_auto_written_by_the_ci_checkout_passes(fresh):
    git(fresh, "config", "gc.auto", "0")
    r = run(fresh)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.parametrize("key,value", [
    ("core.fsmonitor", "/bin/true"), ("core.hooksPath", "/tmp/hooks"), ("core.sshCommand", "ssh -v"),
    ("core.pager", "less"), ("core.editor", "vi"), ("core.worktree", "/tmp/elsewhere"),
    ("remote.origin.uploadpack", "/bin/true"), ("remote.origin.receivepack", "/bin/true"),
    ("remote.origin.proxy", "http://x.invalid"), ("remote.origin.vcs", "x"),
    ("branch.main.pushremote", "origin"),
])
def test_a_key_that_runs_a_command_or_redirects_git_fails(fresh, key, value):
    git(fresh, "config", key, value)
    r = run(fresh)
    assert r.returncode == 1, r.stdout
    assert key.lower().split(".")[0] in r.stdout.lower()


@pytest.mark.parametrize("key,value", [
    ("core.ignorecase", "false"), ("core.precomposeunicode", "true"), ("core.symlinks", "true"),
    ("remote.origin.url", "https://example.invalid/r.git"), ("remote.origin.pushurl", "https://example.invalid/p.git"),
    ("remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*"),
    ("branch.main.remote", "origin"), ("branch.main.merge", "refs/heads/main"), ("branch.main.rebase", "true"),
])
def test_the_exact_keys_git_writes_itself_pass(fresh, key, value):
    git(fresh, "config", key, value)
    r = run(fresh)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.parametrize("key,value", [
    ("core.hooksPath", "/tmp/hooks"), ("core.fsmonitor", "FAKE-value"),
    ("core.sshCommand", "FAKE-value"), ("include.path", "FAKE-value"),
])
def test_a_dangerous_key_in_config_worktree_fails(tmp_path, fresh, key, value):
    git(fresh, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "m")
    git(fresh, "config", "extensions.worktreeConfig", "true")
    wt = tmp_path / "wt"
    git(fresh, "worktree", "add", "-q", "-b", "task", str(wt))
    git(wt, "config", "--worktree", key, value)
    r = run(fresh)
    assert r.returncode == 1 and key.lower() in r.stdout.lower()


@pytest.mark.parametrize("key", ["core.hooksPath", "core.fsmonitor", "core.sshCommand", "include.path"])
def test_a_dangerous_key_in_the_main_worktrees_config_worktree_fails(fresh, key):
    git(fresh, "config", "extensions.worktreeConfig", "true")
    git(fresh, "config", "--worktree", key, "FAKE-value")
    r = run(fresh)
    assert r.returncode == 1, r.stdout
    assert key.lower() in r.stdout.lower()


def test_sparse_checkout_keys_in_config_worktree_pass(fresh):
    git(fresh, "config", "extensions.worktreeConfig", "true")
    for key, value in (("core.sparseCheckout", "true"), ("core.sparseCheckoutCone", "true"), ("index.sparse", "false")):
        git(fresh, "config", "--worktree", key, value)
    r = run(fresh)
    assert r.returncode == 0, r.stdout + r.stderr


def test_sparse_checkout_keys_in_the_shared_config_still_fail(fresh):
    git(fresh, "config", "core.sparseCheckout", "true")
    assert run(fresh).returncode == 1


def test_a_worktree_identity_in_config_worktree_passes(tmp_path, fresh):
    git(fresh, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "m")
    git(fresh, "config", "extensions.worktreeConfig", "true")
    wt = tmp_path / "wt"
    git(fresh, "worktree", "add", "-q", "-b", "task", str(wt))
    git(wt, "config", "--worktree", "user.name", "w")
    git(wt, "config", "--worktree", "user.email", "w@w.invalid")
    r = run(fresh)
    assert r.returncode == 0, r.stdout + r.stderr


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
