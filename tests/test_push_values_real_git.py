"""The value check agrees with the git binary on this machine: a value we allow is a value git reads without error,
and a case variant we refuse is one git itself rejects. If git's parsing changes, these tests fail."""

import subprocess

import pytest

from moshpit.integrations import push
from tests.conftest import run_git

KEY = {"key": "~/.ssh/FAKE"}


@pytest.fixture
def clone(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(origin)], check=True)
    run_git(origin, "commit", "-q", "--allow-empty", "-m", "i")
    repo = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True)
    return repo


def git_reads(repo, key, value):
    """True if the git binary reads `key=value` without error, by a command that really reads that key."""
    base = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    if key.endswith("rebase"):  # pull.rebase and branch.<name>.rebase
        cmd = [*base, "-c", f"{key}={value}", "pull", "-q"]
    elif key == "remote.origin.partialclonefilter":  # the filter parser every --filter and this key share
        cmd = [*base, "rev-list", "--objects", f"--filter={value}", "HEAD"]
    else:
        cmd = [*base, "-c", f"{key}={value}", "commit", "-q", "--allow-empty", "-m", "x"]
    return subprocess.run(cmd, capture_output=True, text=True).returncode == 0


def ours_allows(repo, key, value):
    run_git(repo, "config", key, value)
    return push._config_problem(repo, push._env(KEY)) is None


ACCEPTED = [
    ("core.filemode", v) for v in ["true", "False", "YES", "no", "On", "OFF", "1", "0", "2", ""]
] + [
    ("core.autocrlf", v) for v in ["input", "INPUT", "true", "FALSE"]
] + [
    ("core.logallrefupdates", v) for v in ["always", "ALWAYS", "true", "false"]
] + [
    ("core.sharedrepository", v) for v in ["umask", "group", "all", "world", "everybody", "0660", "07777", "true", "false"]
] + [
    ("pull.rebase", v) for v in ["merges", "m", "interactive", "i", "true", "False", "1", "0"]
] + [
    ("branch.main.rebase", v) for v in ["merges", "m", "interactive", "i", "true", "no"]
] + [
    ("remote.origin.partialclonefilter", v) for v in ["blob:none", "blob:limit=1m", "tree:0", "object:type=tag"]
]


@pytest.mark.parametrize("key,value", ACCEPTED, ids=[f"{k}={v}" for k, v in ACCEPTED])
def test_a_value_we_allow_is_one_git_reads(clone, key, value):
    assert git_reads(clone, key, value), "git rejects a value the check allows"
    assert ours_allows(clone, key, value)


# Case variants of a word git compares case-sensitively. Git rejects each of them, and so do we.
REJECTED = [
    ("core.sharedrepository", "UMASK"), ("core.sharedrepository", "Group"), ("core.sharedrepository", "ALL"),
    ("pull.rebase", "MERGES"), ("pull.rebase", "M"), ("branch.main.rebase", "I"), ("branch.main.rebase", "Interactive"),
    ("remote.origin.partialclonefilter", "BLOB:NONE"), ("remote.origin.partialclonefilter", "Tree:0"),
]


@pytest.mark.parametrize("key,value", REJECTED, ids=[f"{k}={v}" for k, v in REJECTED])
def test_a_case_variant_git_rejects_is_refused(clone, key, value):
    assert not git_reads(clone, key, value), "git now accepts this variant: update the exact-case lists"
    assert not ours_allows(clone, key, value)
