"""Tests for locating session files: encode_cwd and repo_cwds (src/moshpit/sessions/locate.py)."""

from moshpit.sessions.locate import encode_cwd, repo_cwds
from tests.conftest import run_git


def test_encode_cwd_replaces_slashes_and_dots():
    assert encode_cwd("/home/a/my.repo") == "-home-a-my-repo"
    assert encode_cwd("/a.b/c.d/e") == "-a-b-c-d-e"
    assert encode_cwd("/plain/path") == "-plain-path"


def test_repo_cwds_is_just_the_repo_without_worktrees(repo):
    assert repo_cwds(repo) == [str(repo)]


def test_repo_cwds_includes_worktree_paths(repo, tmp_path):
    wt = tmp_path / "wt-one"
    run_git(repo, "worktree", "add", "-b", "wt-one", str(wt), "main")
    assert repo_cwds(repo) == [str(repo), str(wt)]


def test_repo_cwds_on_git_failure_is_just_the_repo(tmp_path):
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    assert repo_cwds(plain) == [str(plain)]