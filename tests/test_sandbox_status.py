"""The Bash sandbox dependencies are checked at start and shown, not found missing at the first run."""
import asyncio
import logging

import pytest
from fastapi.testclient import TestClient

from moshpit import sandbox
from moshpit.api import create_app
from moshpit.privacy import short_reason
from moshpit.workers import claude
from moshpit.workers.claude import ClaudeAdapter
from tests.test_claude_adapter import FakeSDK, spec
from tests.test_runs import Env


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    yield e
    e.close()


def test_status_ok_when_the_tools_are_there(monkeypatch):
    monkeypatch.setattr(claude, "sandbox_missing", lambda: [])
    notes = ["sandboxed network not available yet: setup commands and package installs do not run"]
    assert claude.sandbox_status() == {"ok": True, "missing": [], "notes": notes, "message": None}


def test_status_names_the_missing_tools(monkeypatch):
    monkeypatch.setattr(claude, "sandbox_missing", lambda: ["socat"])
    s = claude.sandbox_status()
    assert not s["ok"] and s["missing"] == ["socat"]
    assert "socat" in s["message"] and "MOSHPIT_EXTRA_PATH" in s["message"]


def test_start_warns_and_health_and_overview_show_it(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(claude, "sandbox_missing", lambda: ["bwrap", "socat"])
    with caplog.at_level(logging.WARNING):
        app = create_app(tmp_path / "db" / "m.db")
    assert any("bwrap and socat not found" in r.getMessage() for r in caplog.records)
    with TestClient(app) as c:
        assert c.get("/v1/health").json()["sandbox"]["missing"] == ["bwrap", "socat"]
        assert c.get("/v1/overview").json()["sandbox"]["ok"] is False


def test_no_warning_when_the_sandbox_can_run(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(claude, "sandbox_missing", lambda: [])
    with caplog.at_level(logging.WARNING):
        create_app(tmp_path / "db" / "m.db")
    assert not any("sandbox" in r.getMessage().lower() for r in caplog.records)


def test_status_says_when_no_agent_run_can_start(monkeypatch):
    monkeypatch.setattr(claude, "sandbox_missing", lambda: [])
    monkeypatch.setattr(sandbox, "available", lambda: (True, ""))
    monkeypatch.setattr(sandbox, "nested_available", lambda: (False, "the system refused"))

    s = claude.sandbox_status()

    assert not s["ok"] and not s["missing"]
    assert "the system refused" in s["message"] and "Project commands still run" in s["message"]


# MOSHPIT_BASH_SANDBOX is not supported: while it is set, with any value, no run starts ----------------------

@pytest.fixture(params=["0", "1", ""], ids=["off", "on", "empty"])
def variable_set(request, monkeypatch):
    monkeypatch.setenv("MOSHPIT_BASH_SANDBOX", request.param)


def test_no_run_starts_while_the_variable_is_set(tmp_path, variable_set):
    sdk = FakeSDK()
    with pytest.raises(claude.SandboxUnavailable) as refused:
        asyncio.run(ClaudeAdapter(sdk).start(spec(tmp_path)))
    assert not sdk.clients
    shown = short_reason(f"{type(refused.value).__name__}: {refused.value}")  # as a run records it
    assert "sandbox switch is no longer supported" in shown and "restart moshpit" in shown, shown
    assert "<secret>" not in shown


def test_moshpit_says_at_start_that_the_variable_is_not_supported(tmp_path, variable_set, caplog):
    with caplog.at_level(logging.WARNING):
        app = create_app(tmp_path / "db" / "m.db")
    assert any("MOSHPIT_BASH_SANDBOX is no longer supported" in r.getMessage() for r in caplog.records)
    with TestClient(app) as c:
        for route in ("/v1/health", "/v1/overview"):
            status = c.get(route).json()["sandbox"]
            assert status["ok"] is False and "No agent run starts" in status["message"]


def test_a_supervised_project_starts_no_run_either(env, monkeypatch):
    monkeypatch.setenv("MOSHPIT_BASH_SANDBOX", "0")

    async def go():
        assert env.conn.execute("SELECT autonomy FROM project WHERE id = 'demo'").fetchone()[0] == "supervised"
        rid = (await env.mgr.start_run("demo", "A-05", env.task()))["id"]
        await env.until(lambda: env.mgr.get_run("demo", rid)["state"] == "failed")
        assert not env.sdk.clients
    asyncio.run(go())
