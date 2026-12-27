"""Package installs (deps) get no network yet: every entry that would install refuses before it spawns anything, with
one fixed reason. It never falls back to a sandbox with the computer's network, and never binds a source by path. Setup
has its own tests (test_setup_network.py)."""

import asyncio
import os
import subprocess

import pytest
from moshpit import sandbox
from moshpit.flow import deps
from moshpit.workers import claude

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


def _deps(tmp_path, repo, spawns):
    ok, out = asyncio.run(deps.install(str(tmp_path), "httpx", "0.27.2"))
    assert ok is False
    return out, [tmp_path / ".venv"]


ENTRIES = {"sandbox deps": _sandbox("deps"), "deps install": _deps}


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
