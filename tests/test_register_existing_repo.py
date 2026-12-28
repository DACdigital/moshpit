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


def test_a_committed_gitignore_missing_from_the_folder_is_not_replaced(client, old):
    (old / ".gitignore").write_text("secrets.txt\n")
    run_git(old, "add", ".gitignore")
    run_git(old, "commit", "-q", "-m", "ignore")
    (old / ".gitignore").unlink()
    head = run_git(old, "rev-parse", "HEAD")
    assert register(client, old).status_code == 201
    assert not (old / ".gitignore").exists() and ".gitignore" not in committed(old, head)


def _detached(repo):
    run_git(repo, "checkout", "-q", "--detach")


def _definition_removed(repo):
    write_template(repo, "Todo", "todo", main_branch="master")
    shutil.rmtree(repo / ".moshpit")


def _definition_uncommitted(repo):
    write_template(repo, "Todo", "todo", commit=False, main_branch="master")


def _definition_dead_link(repo):
    (repo / ".moshpit").symlink_to("nowhere")


@pytest.mark.parametrize("prepare", [_detached, _definition_removed, _definition_uncommitted,
                                     _definition_dead_link])
def test_a_refused_registration_writes_no_git_config(client, old, prepare):
    prepare(old)
    config = (old / ".git" / "config").read_bytes()
    assert register(client, old).status_code == 409
    assert (old / ".git" / "config").read_bytes() == config


@pytest.mark.usefixtures("repo_hooks_run")
def test_the_retry_after_a_failed_commit_commits_the_gitignore_moshpit_wrote(client, old, tmp_path):
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "pre-commit").write_text("#!/bin/sh\nexit 1\n")
    (hooks / "pre-commit").chmod(0o755)
    run_git(old, "config", "core.hooksPath", str(hooks))
    assert register(client, old).status_code == 409
    shutil.rmtree(old / ".moshpit")  # what the message says to do
    run_git(old, "config", "--unset", "core.hooksPath")
    assert register(client, old).status_code == 201
    assert run_git(old, "status", "--porcelain") == ""
    assert run_git(old, "show", "HEAD:.gitignore").startswith("__pycache__/")


def test_a_linked_gitignore_stays_as_it_is_and_is_not_committed(client, old):
    (old / "ignore-list").write_text("notes.txt\n")
    (old / ".gitignore").symlink_to("ignore-list")
    head = run_git(old, "rev-parse", "HEAD")
    assert register(client, old).status_code == 201
    assert ".gitignore" not in committed(old, head) and (old / ".gitignore").is_symlink()


@pytest.mark.usefixtures("repo_hooks_run")
def test_committing_what_the_message_names_leaves_nothing_behind(client, old, tmp_path, capsys):
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "pre-commit").write_text("#!/bin/sh\nexit 1\n")
    (hooks / "pre-commit").chmod(0o755)
    run_git(old, "config", "core.hooksPath", str(hooks))
    said = (".moshpit/ and .gitignore were written but not committed; commit them yourself, "
            "or remove .moshpit/ and run init again")
    for attempt in ("first", "retry"):
        r = register(client, old)
        assert r.status_code == 409 and r.json()["error"]["message"] == said, (attempt, r.text)
    capsys.readouterr()
    assert main(["init", str(old), "--db", str(tmp_path / "cli.db")]) == 1
    assert capsys.readouterr().err == f"error: {said}\n"
    run_git(old, "config", "--unset", "core.hooksPath")
    run_git(old, "add", ".moshpit", ".gitignore")
    run_git(old, "commit", "-q", "-m", "what the message names")
    assert register(client, old).status_code == 201
    assert run_git(old, "status", "--porcelain") == ""


@pytest.mark.parametrize("locked", [False, True], ids=["free config", "locked config"])
def test_a_committed_definition_registers_and_gets_the_identity_when_it_can(client, old, locked):
    write_template(old, "Todo", "todo", main_branch="master")
    if locked:
        (old / ".git" / "config.lock").write_text("")
    assert register(client, old).status_code == 201
    assert ("name = todo-po" in (old / ".git" / "config").read_text()) is not locked


@pytest.mark.parametrize("branch", ["master", "main"], ids=["no main", "with main"])
def test_init_refuses_a_detached_head_before_anything_is_written(old, tmp_path, capsys, branch):
    run_git(old, "branch", "-m", "master", branch)
    run_git(old, "checkout", "-q", "--detach")
    head = run_git(old, "rev-parse", "HEAD")
    assert main(["init", str(old), "--db", str(tmp_path / "cli.db")]) == 2
    assert capsys.readouterr().err == (
        "error: no branch is checked out (detached HEAD); check out a branch, then try again\n")
    assert run_git(old, "rev-parse", "HEAD") == head and not (old / ".moshpit").exists()


@pytest.mark.parametrize("switch", [("-b",), ("--orphan",)], ids=["branch", "branch with no commit"])
def test_another_branch_than_main_is_refused_when_main_exists(client, old, tmp_path, capsys, switch):
    run_git(old, "branch", "-m", "master", "main")
    run_git(old, "checkout", "-q", *switch, "feature/x")
    log = run_git(old, "log", "--all", "--format=%H")
    said = ("main is the main branch of this repository, but feature/x is checked out; "
            "check out main, then try again")
    r = register(client, old)
    assert r.status_code == 409 and r.json()["error"]["message"] == said, r.text
    capsys.readouterr()
    assert main(["init", str(old), "--db", str(tmp_path / "cli.db")]) == 2
    assert capsys.readouterr().err == f"error: {said}\n"
    assert run_git(old, "log", "--all", "--format=%H") == log and not (old / ".moshpit").exists()


def test_a_commit_refused_during_a_merge_leaves_nothing_staged(client, old):
    run_git(old, "checkout", "-q", "-b", "side")
    (old / "side.txt").write_text("side\n")
    run_git(old, "add", "side.txt")
    run_git(old, "commit", "-q", "-m", "side")
    run_git(old, "checkout", "-q", "master")
    run_git(old, "merge", "-q", "--no-ff", "--no-commit", "side")
    r = register(client, old)
    assert r.status_code == 409 and r.json()["error"]["code"] == "COMMIT_FAILED", r.text
    assert run_git(old, "diff", "--cached", "--name-only") == "side.txt"
    assert (old / ".moshpit" / "project.yaml").exists()


def _on_a_feature_branch(repo, on_main):
    """A committed definition on the checked out feature/x; `on_main` says whether main holds it too."""
    run_git(repo, "branch", "-m", "master", "main")
    if on_main:
        write_template(repo, "Todo", "todo", main_branch="main")
    run_git(repo, "checkout", "-q", "-b", "feature/x")
    if not on_main:
        write_template(repo, "Todo", "todo", main_branch="main")


def test_a_definition_that_is_not_on_the_main_branch_is_refused(client, old, tmp_path, capsys):
    _on_a_feature_branch(old, on_main=False)
    config = (old / ".git" / "config").read_bytes()
    said = (".moshpit/project.yaml is not committed on main, the main branch; "
            "commit it there, for example by merging this branch into main, then try again")
    r = register(client, old)
    assert r.status_code == 409 and r.json()["error"]["message"] == said, r.text
    capsys.readouterr()
    assert main(["init", str(old), "--db", str(tmp_path / "cli.db")]) == 1
    assert capsys.readouterr().err == f"error: {said}\n"
    assert client.get("/v1/projects").json()["items"] == []
    assert (old / ".git" / "config").read_bytes() == config


@pytest.mark.parametrize("caller", ["api", "init"])
def test_a_definition_on_main_registers_from_a_feature_branch(client, old, tmp_path, caller):
    _on_a_feature_branch(old, on_main=True)
    if caller == "api":
        r = register(client, old)
        assert r.status_code == 201 and r.json()["main_branch"] == "main", r.text
    else:
        assert main(["init", str(old), "--db", str(tmp_path / "cli.db")]) == 0


def test_an_uncommitted_definition_is_refused_also_when_the_main_branch_holds_one(client, old):
    run_git(old, "branch", "-m", "master", "main")
    run_git(old, "branch", "feature/x")
    write_template(old, "Todo", "todo", main_branch="main")
    run_git(old, "checkout", "-q", "feature/x")
    write_template(old, "Other", "other", commit=False, main_branch="main")
    r = register(client, old)
    assert r.status_code == 409 and r.json()["error"]["code"] == "COMMIT_FAILED", r.text
    assert client.get("/v1/projects").json()["items"] == []


def test_a_definition_with_another_id_than_the_typed_name_registers_under_its_own(client, old):
    write_template(old, "Shop", "shop", main_branch="master")
    r = client.post("/v1/projects", json={"name": "My Shop", "repo_path": str(old),
                                          "sources": [{"kind": "text", "ref": "idea", "text": "sell things"}]})
    assert r.status_code == 201, r.text
    assert r.json()["id"] == "shop" and len(r.json()["sources"]["added"]) == 1 and not r.json()["sources"]["failed"]
    assert "name = shop-po" in (old / ".git" / "config").read_text()


def test_a_committed_gitignore_edited_to_the_default_text_is_not_committed(client, old, tmp_path):
    write_template(init_repo(tmp_path.parent / f"{tmp_path.name}-default"), "Other", "other")
    default = (tmp_path.parent / f"{tmp_path.name}-default" / ".gitignore").read_text()
    (old / ".gitignore").write_text("secrets.txt\n")
    run_git(old, "add", ".gitignore")
    run_git(old, "commit", "-q", "-m", "ignore")
    (old / ".gitignore").write_text(default)
    head = run_git(old, "rev-parse", "HEAD")
    assert register(client, old).status_code == 201
    assert ".gitignore" not in committed(old, head)
