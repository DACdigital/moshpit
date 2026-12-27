"""Registering a repository that already has a history: its own branch, its own files, its own definition."""

import shutil

import pytest
from fastapi.testclient import TestClient

from moshpit.api import create_app
from moshpit.template import TemplateError, write_template
from tests.conftest import init_repo, run_git


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path / "db" / "api.db")) as c:
        yield c


@pytest.fixture
def old(tmp_path):
    """A project of its own on `master`, with no `main` branch and no remote."""
    repo = init_repo(tmp_path.parent / f"{tmp_path.name}-old")
    run_git(repo, "branch", "-m", "main", "master")
    return repo


def register(client, repo):
    return client.post("/v1/projects", json={"name": "Todo", "repo_path": str(repo)})


def committed(repo, since):
    return run_git(repo, "diff", "--name-only", since, "HEAD").splitlines()


def test_a_repo_without_main_registers_on_its_own_branch(client, old):
    r = register(client, old)
    assert r.status_code == 201, r.text
    assert r.json()["main_branch"] == "master"


def test_a_repo_with_no_commit_registers_on_the_branch_it_is_on(client, tmp_path):
    repo = tmp_path.parent / f"{tmp_path.name}-new"
    repo.mkdir()
    run_git(repo, "init", "-q", "-b", "master")
    r = register(client, repo)
    assert r.status_code == 201, r.text
    assert r.json()["main_branch"] == "master"


def test_a_detached_head_is_refused_before_anything_is_written(client, old):
    run_git(old, "checkout", "-q", "--detach")
    head = run_git(old, "rev-parse", "HEAD")
    r = register(client, old)
    assert r.status_code == 409 and "branch" in r.json()["error"]["message"], r.text
    assert run_git(old, "rev-parse", "HEAD") == head and not (old / ".moshpit").exists()


def test_the_persons_own_gitignore_changes_are_not_committed(client, old):
    (old / ".gitignore").write_text("*.local\n")
    run_git(old, "add", ".gitignore")
    run_git(old, "commit", "-q", "-m", "ignore")
    (old / ".gitignore").write_text("*.local\nnotes.txt\n")
    head = run_git(old, "rev-parse", "HEAD")
    assert register(client, old).status_code == 201
    assert ".gitignore" not in committed(old, head)
    assert run_git(old, "status", "--porcelain") == "M .gitignore"


def test_an_untracked_gitignore_stays_untracked(client, old):
    (old / ".gitignore").write_text("notes.txt\n")
    head = run_git(old, "rev-parse", "HEAD")
    assert register(client, old).status_code == 201
    assert ".gitignore" not in committed(old, head)
    assert run_git(old, "status", "--porcelain") == "?? .gitignore"


def test_a_committed_definition_is_not_replaced_when_its_folder_is_missing(client, old):
    write_template(old, "Todo", "todo", main_branch="master")
    shutil.rmtree(old / ".moshpit")
    head = run_git(old, "rev-parse", "HEAD")
    r = register(client, old)
    assert r.status_code == 409 and "git checkout HEAD -- .moshpit" in r.json()["error"]["message"], r.text
    assert run_git(old, "rev-parse", "HEAD") == head and not (old / ".moshpit").exists()
    with pytest.raises(TemplateError):
        write_template(old, "Todo", "todo", main_branch="master")
    run_git(old, "checkout", "-q", "HEAD", "--", ".moshpit")
    assert register(client, old).status_code == 201


def test_a_repo_with_no_commit_on_a_task_branch_is_refused(client, tmp_path):
    repo = tmp_path.parent / f"{tmp_path.name}-task"
    repo.mkdir()
    run_git(repo, "init", "-q", "-b", "task/x")
    r = register(client, repo)
    assert r.status_code == 409 and "task" in r.json()["error"]["message"], r.text
    assert not (repo / ".moshpit").exists()
