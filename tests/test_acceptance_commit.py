"""A scenarios write and its commit are one step (as for the discovery sources): when the commit fails, the scenario
file comes back as it was and nothing is left behind. The commit fails for real: a pre-commit hook that exits 1."""

import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from moshpit import db
from moshpit.flow import acceptance
from moshpit.flow.gitio import REPO_LOCK
from moshpit.gates.errors import GateError
from moshpit.safe_read import ReadError
from tests.conftest import run_git

S1 = {"id": "S1", "title": "Add two numbers", "covers": [1], "given": "a calculator", "when": "I add 1 and 2",
      "then": "I see 3"}


def _prepare(conn, repo):
    """The rows write_scenarios reads: the project, a spec with one criterion, and a scenario set in `writing`."""
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('demo', 'u-demo', 'Demo', ?, ?)",
                 (str(repo), db.now()))
    conn.execute("INSERT INTO spec (project_id, item_id, body, status) VALUES ('demo', 'R-1', '1. It works.', 'approved')")
    conn.execute("INSERT INTO scenario_set (project_id, item_id, status, updated_at)"
                 " VALUES ('demo', 'R-1', 'writing', ?)", (db.now(),))
    conn.commit()


def _break_commits(repo):
    """Plant a pre-commit hook that fails: every commit of the repo fails for real from now on."""
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)


def _write(repo, conn):
    return acceptance.write_scenarios(conn, None, {"id": "demo", "repo_path": str(repo)}, "R-1", [S1], None,
                                      agent_id="po-1")


def _status(conn):
    row = conn.execute("SELECT status FROM scenario_set WHERE project_id = 'demo' AND item_id = 'R-1'").fetchone()
    return row["status"]


@pytest.mark.usefixtures("repo_hooks_run")
def test_a_failed_commit_removes_a_new_scenario_file(repo, conn):
    """No earlier file: when the commit fails nothing is left of the scenarios that could not be committed."""
    _prepare(conn, repo)
    _break_commits(repo)
    with pytest.raises(GateError) as e:
        _write(repo, conn)
    assert e.value.code == "GIT_FAILED"
    assert not (repo / ".moshpit" / "scenarios" / "R-1.md").exists()
    assert run_git(repo, "status", "--porcelain") == ""
    assert _status(conn) == "writing"


@pytest.mark.usefixtures("repo_hooks_run")
def test_a_failed_commit_puts_back_the_earlier_scenario_file(repo, conn):
    """An earlier file (the rejected set being revised): the file comes back with the earlier bytes."""
    _prepare(conn, repo)
    path = repo / ".moshpit" / "scenarios" / "R-1.md"
    path.parent.mkdir(parents=True)
    path.write_text("# the earlier scenarios\n")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "earlier scenarios")
    earlier = path.read_bytes()
    _break_commits(repo)
    with pytest.raises(GateError) as e:
        _write(repo, conn)
    assert e.value.code == "GIT_FAILED"
    assert path.read_bytes() == earlier
    assert run_git(repo, "status", "--porcelain") == ""
    assert _status(conn) == "writing"


@pytest.mark.usefixtures("repo_hooks_run")
def test_a_failed_commit_over_a_linked_file_leaves_no_file_and_the_target_alone(repo, conn, tmp_path):
    """A link at the name is replaced, not read: the commit error is the one reported."""
    _prepare(conn, repo)
    victim = tmp_path / "victim"
    victim.write_text("keep")
    path = repo / ".moshpit" / "scenarios" / "R-1.md"
    path.parent.mkdir(parents=True)
    path.symlink_to(victim)
    _break_commits(repo)
    with pytest.raises(GateError) as e:
        _write(repo, conn)
    assert e.value.code == "GIT_FAILED"
    assert victim.read_text() == "keep"
    assert not path.exists() and not path.is_symlink()


def test_an_unreadable_earlier_file_stops_the_write_and_stays(repo, conn, monkeypatch):
    """What cannot be read cannot be put back, so nothing is written over it."""
    _prepare(conn, repo)
    path = repo / ".moshpit" / "scenarios" / "R-1.md"
    path.parent.mkdir(parents=True)
    path.write_text("# the earlier scenarios\n")
    real = os.open

    def denied(name, *args, **kwargs):  # the call refuses: a chmod would not stop root
        if name == "R-1.md":
            raise PermissionError(13, "Permission denied")
        return real(name, *args, **kwargs)

    with monkeypatch.context() as m, pytest.raises(ReadError, match="R-1.md cannot be read"):
        m.setattr(os, "open", denied)
        _write(repo, conn)
    assert path.read_text() == "# the earlier scenarios\n"
    assert _status(conn) == "writing"


def _lock_is_free():
    """Asked from another thread: the lock is reentrant, so its own holder would always get it."""
    def take():
        got = REPO_LOCK.acquire(blocking=False)
        if got:
            REPO_LOCK.release()
        return got
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(take).result()


def test_a_second_writer_waits_until_a_failed_write_is_put_back(repo, conn, monkeypatch):
    """The repo lock covers the read, the write, the commit and the putting back: no other writer can come between."""
    _prepare(conn, repo)
    free = []
    read, write = acceptance.snapshot, acceptance.write_bytes_under

    def snapshot(*args):
        free.append(_lock_is_free())
        return read(*args)

    def write_bytes(*args):
        free.append(_lock_is_free())
        write(*args)

    def failing_commit(*args):
        free.append(_lock_is_free())
        raise GateError(500, "GIT_FAILED", "commit failed")

    def restore(*args):
        free.append(_lock_is_free())

    monkeypatch.setattr(acceptance, "snapshot", snapshot)
    monkeypatch.setattr(acceptance, "write_bytes_under", write_bytes)
    monkeypatch.setattr(acceptance, "commit_paths", failing_commit)
    monkeypatch.setattr(acceptance, "restore_file", restore)
    with pytest.raises(GateError):
        _write(repo, conn)
    assert free == [False, False, False, False]
