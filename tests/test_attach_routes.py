"""Attaching an existing project: the folder is looked at and nothing of it changes before the person says yes."""

import hashlib
import os
import subprocess

import pytest
from fastapi.testclient import TestClient

from moshpit import db, gitsafe
from moshpit.api import create_app
from tests.conftest import init_repo, run_git


@pytest.fixture
def database(tmp_path):
    return tmp_path / "db" / "api.db"


@pytest.fixture
def client(database):
    with TestClient(create_app(database)) as c:
        yield c


@pytest.fixture
def repo(tmp_path):
    """A project on `master` with a tracked change and an untracked file."""
    repo = init_repo(tmp_path.parent / f"{tmp_path.name}-code")
    run_git(repo, "branch", "-m", "main", "master")
    (repo / "README.md").write_text("changed, not committed\n")
    (repo / "notes.txt").write_text("untracked\n")
    return repo


def attach(client, repo, name="Invoice desk", **more):
    return client.post("/v1/attach", json={"name": name, "repo_path": str(repo), **more})


def checksum(folder):
    """Every path of the folder with `.git` in it: what it is, its mode and its bytes."""
    seen = {}
    for root, dirs, files in os.walk(folder):
        for name in dirs + files:
            path = os.path.join(root, name)
            mode = os.lstat(path).st_mode
            data = os.readlink(path).encode() if os.path.islink(path) else b""
            if os.path.isfile(path) and not os.path.islink(path):
                with open(path, "rb") as f:
                    data = f.read()
            seen[os.path.relpath(path, folder)] = (mode, hashlib.sha256(data).hexdigest())
    return seen


def test_attaching_says_what_is_there_and_changes_nothing(client, repo):
    before = checksum(repo)
    made = attach(client, repo)
    assert made.status_code == 201, made.text
    body = made.json()
    commit = run_git(repo, "rev-parse", "HEAD")
    assert (body["id"], body["name"], body["state"], body["branch"], body["commit"]) == (
        "invoice-desk", "Invoice desk", "looking", "master", commit)
    checkout = body["checkout"]
    assert (checkout["changed"], checkout["untracked"]) == (["README.md"], ["notes.txt"])
    assert checkout["fetch_problem"] == "there is no remote to fetch from"
    assert client.get("/v1/attach/invoice-desk").json() == body
    assert checksum(repo) == before


def test_an_attached_folder_is_not_a_project(client, repo):
    assert attach(client, repo).status_code == 201
    assert client.get("/v1/projects").json() == {"items": []}
    assert client.get("/v1/projects/invoice-desk").status_code == 404


def test_attaching_fetches_and_moves_only_the_remote_branches(client, tmp_path, monkeypatch):
    monkeypatch.setattr(gitsafe, "EXTRA_PROTOCOLS", ("file",))
    origin = init_repo(tmp_path.parent / f"{tmp_path.name}-origin")
    clone = tmp_path.parent / f"{tmp_path.name}-clone"
    subprocess.run(["git", "clone", "-q", f"file://{origin}", str(clone)], check=True)
    head = run_git(clone, "rev-parse", "HEAD")
    run_git(origin, "commit", "-q", "--allow-empty", "-m", "second")
    body = attach(client, clone).json()
    checkout = body["checkout"]
    assert (checkout["fetch_problem"], checkout["upstream"], checkout["behind"]) == (None, "origin/main", 1)
    assert checkout["last_fetch"]
    assert run_git(clone, "rev-parse", "HEAD") == head
    # looking again does not fetch: what the first look found stands
    run_git(origin, "commit", "-q", "--allow-empty", "-m", "third")
    again = client.get(f"/v1/attach/{body['id']}").json()["checkout"]
    assert (again["behind"], again["last_fetch"]) == (1, checkout["last_fetch"])


def test_the_attachment_is_still_there_after_a_restart(database, repo):
    with TestClient(create_app(database)) as first:
        made = attach(first, repo).json()
    with TestClient(create_app(database)) as second:
        assert second.get(f"/v1/attach/{made['id']}").json() == made


def test_an_unknown_attachment_is_not_found(client):
    assert client.get("/v1/attach/nothing").json()["error"]["code"] == "ATTACH_NOT_FOUND"


def _plain_folder(repo):
    path = repo.parent / f"{repo.name}-plain"
    path.mkdir()
    return path


def _subfolder(repo):
    (repo / "src").mkdir()
    return repo / "src"


def _linked_worktree(repo):
    path = repo.parent / f"{repo.name}-worktree"
    run_git(repo, "worktree", "add", "-q", "-b", "other", str(path))
    return path


def _detached(repo):
    run_git(repo, "checkout", "-q", "--detach")
    return repo


def _has_moshpit(repo):
    (repo / ".moshpit").mkdir()
    return repo


def _dead_moshpit_link(repo):
    (repo / ".moshpit").symlink_to("nowhere")
    return repo


def _removed_moshpit(repo):
    (repo / ".moshpit").mkdir()
    (repo / ".moshpit" / "project.yaml").write_text("id: x\n")
    run_git(repo, "add", ".moshpit")
    run_git(repo, "commit", "-qm", "with moshpit")
    (repo / ".moshpit" / "project.yaml").unlink()
    (repo / ".moshpit").rmdir()
    return repo


@pytest.mark.parametrize(("make", "status", "code"), [
    (_plain_folder, 409, "NOT_READABLE_REPO"),
    (_subfolder, 409, "NOT_READABLE_REPO"),
    (_linked_worktree, 409, "NOT_READABLE_REPO"),
    (_detached, 409, "ATTACH_REFUSED"),
    (_has_moshpit, 409, "ALREADY_HAS_MOSHPIT"),
    (_dead_moshpit_link, 409, "ALREADY_HAS_MOSHPIT"),
    (_removed_moshpit, 409, "ATTACH_REFUSED"),
    (lambda repo: repo / "missing", 404, "PATH_NOT_FOUND"),
    (lambda repo: f"{repo}/../{repo.name}", 400, "PATH_INVALID"),
])
def test_a_folder_that_cannot_be_attached_is_refused(client, repo, make, status, code):
    path = make(repo)
    before = checksum(repo)
    refused = attach(client, path)
    assert (refused.status_code, refused.json()["error"]["code"]) == (status, code), refused.text
    assert checksum(repo) == before
    assert client.get("/v1/attach/invoice-desk").status_code == 404


def test_a_folder_in_moshpits_own_data_is_refused(client, database):
    own = init_repo(database.parent / "inside")
    assert attach(client, own).json()["error"]["code"] == "PATH_DENIED"


def test_a_folder_that_later_leads_into_moshpits_data_is_not_read(client, database, repo):
    attach(client, repo)
    own = init_repo(database.parent / "inside")
    repo.rename(repo.parent / f"{repo.name}-moved")
    repo.symlink_to(own)
    assert client.get("/v1/attach/invoice-desk").json()["error"]["code"] == "PATH_DENIED"


def test_the_same_folder_or_name_is_not_attached_twice(client, repo, tmp_path):
    assert attach(client, repo).status_code == 201
    assert attach(client, repo, name="Another").json()["error"]["code"] == "PROJECT_EXISTS"
    other = init_repo(tmp_path.parent / f"{tmp_path.name}-second")
    assert attach(client, other).json()["error"]["code"] == "PROJECT_EXISTS"


def test_a_project_that_is_there_is_not_attached(client, tmp_path):
    taken = init_repo(tmp_path.parent / f"{tmp_path.name}-taken")
    assert client.post("/v1/projects", json={"name": "Todo", "repo_path": str(taken)}).status_code == 201
    other = init_repo(tmp_path.parent / f"{tmp_path.name}-other")
    assert attach(client, other, name="Todo").json()["error"]["code"] == "PROJECT_EXISTS"
    run_git(taken, "rm", "-rq", ".moshpit")
    run_git(taken, "commit", "-qm", "without moshpit")
    assert attach(client, taken, name="New name").json()["error"]["code"] == "PROJECT_EXISTS"


@pytest.mark.parametrize("body", [
    {"name": "", "repo_path": "/x"}, {"name": "  ", "repo_path": "/x"}, {"name": "A", "repo_path": ""},
    {"name": "A", "repo_path": "/x", "share": 0}, {"name": "A", "repo_path": "/x", "max_parallel_agents": 0},
    {"name": "A", "repo_path": "/x", "project_type": "no such type"},
])
def test_a_bad_request_is_refused(client, body):
    assert client.post("/v1/attach", json=body).status_code == 422


def test_an_older_database_gets_the_table(database, repo):
    db.init_db(database)
    conn = db.connect(database)
    conn.execute("DROP TABLE attach")
    conn.execute("UPDATE schema_version SET version = 48")
    conn.commit()
    conn.close()
    with TestClient(create_app(database)) as client:
        assert attach(client, repo).status_code == 201
