"""A project repo's `.git` must be a real directory: push pins git to it and refuses any other shape, so registering a
linked worktree, a submodule checkout or a --separate-git-dir clone is refused at creation, with a reason that says why."""

import os

import pytest

from tests.conftest import run_git
from tests.test_api import client  # noqa: F401  (fixture)

CODE = "REPO_GIT_NOT_A_DIRECTORY"


def register(client, path):
    return client.post("/v1/projects", json={"name": "Shape", "repo_path": str(path)})


def refused(r):
    assert r.status_code == 400, r.text
    body = r.json()
    assert CODE in r.text
    assert "real directory" in r.text and "worktree" in r.text, body


def test_a_linked_worktree_is_refused(client, repo, tmp_path):
    wt = tmp_path / "wt"
    run_git(repo, "worktree", "add", "-q", "-b", "other", str(wt))
    refused(register(client, wt))


def test_a_separate_git_dir_clone_is_refused(client, tmp_path):
    clone = tmp_path / "sep"
    clone.mkdir()
    run_git(clone, "init", "-q", "-b", "main", "--separate-git-dir", str(tmp_path / "sep-git"))
    assert (clone / ".git").is_file()
    refused(register(client, clone))


def test_a_submodule_style_gitdir_file_is_refused(client, repo, tmp_path):
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / ".git").write_text(f"gitdir: {repo / '.git'}\n")
    refused(register(client, sub))


def test_a_dotgit_symlink_is_refused(client, repo, tmp_path):
    link = tmp_path / "linked"
    link.mkdir()
    os.symlink(repo / ".git", link / ".git")
    refused(register(client, link))


def test_a_normal_clone_is_still_accepted(client, repo):
    r = register(client, repo)
    assert r.status_code == 201, r.text


@pytest.mark.parametrize("path", ["nope"])
def test_a_missing_repo_keeps_its_own_error(client, tmp_path, path):
    r = register(client, tmp_path / path)
    assert r.status_code == 400 and "REPO_NOT_FOUND" in r.text
