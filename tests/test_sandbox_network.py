"""Network for deps and setup is off: the user-mode stack cannot hand the sandbox its bind fds yet (a current pasta
closes every inherited fd before it starts its command). So every entry that asks for network="user" refuses before
it spawns anything, with one fixed reason. It never falls back to a plain sandbox with a network, and never binds a
source by path."""

import asyncio
import contextlib
import os
import subprocess

import pytest
from fastapi.testclient import TestClient

from moshpit import sandbox
from moshpit.api import create_app
from moshpit.db import connect
from moshpit.flow import deps
from moshpit.workers import claude
from moshpit.worktree import WorktreeError, WorktreeManager
from tests.command_store import set_command

REASON = "sandboxed network not available yet"


class _Seen(list):
    armed = True


@pytest.fixture
def spawns(monkeypatch):
    """Every bwrap or pasta start, recorded and refused; other processes (git) run as usual. `seen.armed = False`
    lets the server's own start-up probe of the sandbox run (it is not a project command)."""
    seen = _Seen()
    real = subprocess.Popen

    def popen(args, *a, **k):
        argv = [str(x) for x in ([args] if isinstance(args, (str, bytes)) else args)]
        if seen.armed and any(os.path.basename(x) in ("bwrap", "pasta") for x in argv):
            seen.append(argv)
            raise AssertionError(f"spawned: {argv[:3]}")
        return real(args, *a, **k)

    monkeypatch.setattr(subprocess, "Popen", popen)
    return seen


def _sandbox(kind):
    def go(tmp_path, repo, spawns):
        r = sandbox.run_project_command(["sh", "-c", "echo ran > ran.txt"], kind=kind, cwd=tmp_path, timeout=20, network="user")
        assert r.limit == "unavailable" and r.returncode is None
        return r.reason, [tmp_path / "ran.txt"]
    return go


def _create(tmp_path, repo, spawns):
    with pytest.raises(WorktreeError) as e:
        WorktreeManager(repo, setup=["touch", "ran.txt"]).create("T-1")
    return str(e.value), [repo / ".worktrees" / "T-1"]


def _run_setup(tmp_path, repo, spawns):
    with pytest.raises(WorktreeError) as e:
        WorktreeManager(repo, setup=["touch", "ran.txt"]).run_setup(tmp_path)
    return str(e.value), [tmp_path / "ran.txt"]


def _deps(tmp_path, repo, spawns):
    ok, out = asyncio.run(deps.install(str(tmp_path), "httpx", "0.27.2"))
    assert ok is False
    return out, [tmp_path / ".venv"]


def _api(tmp_path, repo, spawns):
    db = tmp_path / "db" / "api.db"
    spawns.armed = False
    app = create_app(db)
    with TestClient(app) as c:
        spawns.armed = True
        assert c.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}).status_code == 201
        with contextlib.closing(connect(db)) as conn:
            set_command(conn, "setup", "touch ran.txt")
        c.post("/v1/projects/demo/tasks", json={"title": "x"})
        r = c.post("/v1/projects/demo/tasks/T-1/worktree")
    assert r.status_code == 409 and r.json()["error"]["code"] == "WORKTREE_FAILED", r.text
    assert str(repo) not in r.text and str(tmp_path) not in r.text and "Traceback" not in r.text
    return r.json()["error"]["message"], [repo / ".worktrees" / "T-1"]


ENTRIES = {"sandbox setup": _sandbox("setup"), "sandbox deps": _sandbox("deps"), "worktree create": _create,
           "worktree setup": _run_setup, "deps install": _deps, "api worktree": _api}


@pytest.mark.parametrize("entry", ENTRIES.values(), ids=ENTRIES.keys())
def test_every_entry_that_asks_for_the_network_refuses_before_it_spawns(tmp_path, repo, spawns, entry):
    text, never_written = entry(tmp_path, repo, spawns)
    assert REASON in text, text
    assert spawns == []
    assert [p for p in never_written if p.exists()] == []


def test_the_status_says_the_network_is_off():
    assert REASON in " ".join(claude.sandbox_status()["notes"])


def test_only_setup_and_deps_may_ask_for_the_network(tmp_path):
    for kind in ("test", "merge_check", "acceptance", "mobile", "render"):
        with pytest.raises(ValueError):
            sandbox.run_project_command(["true"], kind=kind, cwd=tmp_path, timeout=5, network="user")
