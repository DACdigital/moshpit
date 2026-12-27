"""Registering a repository that already has a history: its own branch, its own files, its own definition."""

import shutil

import pytest
from fastapi.testclient import TestClient

from moshpit.api import create_app
from moshpit.cli import main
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


@pytest.mark.parametrize("branch", ["master", "main"], ids=["no main", "with main"])
def test_a_detached_head_is_refused_before_anything_is_written(client, old, branch):
    run_git(old, "branch", "-m", "master", branch)
    run_git(old, "checkout", "-q", "--detach")
    head = run_git(old, "rev-parse", "HEAD")
    r = register(client, old)
    assert r.status_code == 409, r.text
    assert r.json()["error"]["message"] == "no branch is checked out (detached HEAD); check out a branch, then try again"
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


NOT_COMMITTED = ".moshpit/ was written but not committed; commit it yourself, or remove .moshpit/ and run init again"


def test_a_commit_that_fails_is_said_and_a_retry_registers_nothing(client, old, tmp_path, capsys):
    (old / ".gitignore").write_text(".*\n")  # git refuses to add an ignored path
    run_git(old, "add", "-f", ".gitignore")
    run_git(old, "commit", "-q", "-m", "ignore dot files")
    head = run_git(old, "rev-parse", "HEAD")
    for attempt in ("first", "retry"):
        r = register(client, old)
        assert r.status_code == 409 and r.json()["error"]["message"] == NOT_COMMITTED, (attempt, r.text)
    capsys.readouterr()
    assert main(["init", str(old), "--db", str(tmp_path / "cli.db")]) == 1
    assert capsys.readouterr().err == f"error: {NOT_COMMITTED}\n"
    assert client.get("/v1/projects").json()["items"] == [] and run_git(old, "rev-parse", "HEAD") == head
    run_git(old, "add", "-f", ".moshpit")
    run_git(old, "commit", "-q", "-m", "definition")
    assert register(client, old).status_code == 201
