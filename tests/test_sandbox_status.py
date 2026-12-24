"""The Bash sandbox dependencies are checked at start and shown, not found missing at the first run."""
import logging

from fastapi.testclient import TestClient

from moshpit import sandbox
from moshpit.api import create_app
from moshpit.workers import claude


def test_sandbox_enabled_helper(monkeypatch):
    monkeypatch.delenv("MOSHPIT_BASH_SANDBOX", raising=False)
    assert claude.sandbox_enabled() is True
    monkeypatch.setenv("MOSHPIT_BASH_SANDBOX", "1")
    assert claude.sandbox_enabled() is True
    monkeypatch.setenv("MOSHPIT_BASH_SANDBOX", "0")
    assert claude.sandbox_enabled() is False
    assert claude.sandbox_settings(())[0] is None


def test_status_ok_when_the_tools_are_there(monkeypatch):
    monkeypatch.delenv("MOSHPIT_BASH_SANDBOX", raising=False)
    monkeypatch.setattr(claude, "sandbox_missing", lambda: [])
    notes = ["sandboxed network not available yet: setup commands and package installs do not run"]
    assert claude.sandbox_status() == {"ok": True, "enabled": True, "missing": [], "notes": notes, "message": None}


def test_status_names_the_missing_tools(monkeypatch):
    monkeypatch.delenv("MOSHPIT_BASH_SANDBOX", raising=False)
    monkeypatch.setattr(claude, "sandbox_missing", lambda: ["socat"])
    s = claude.sandbox_status()
    assert not s["ok"] and s["enabled"] and s["missing"] == ["socat"]
    assert "socat" in s["message"] and "MOSHPIT_EXTRA_PATH" in s["message"]


def test_status_says_when_the_sandbox_is_off(monkeypatch):
    monkeypatch.setenv("MOSHPIT_BASH_SANDBOX", "0")
    s = claude.sandbox_status()
    assert not s["ok"] and not s["enabled"] and "without isolation" in s["message"]


def test_start_warns_and_health_and_overview_show_it(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("MOSHPIT_BASH_SANDBOX", raising=False)
    monkeypatch.setattr(claude, "sandbox_missing", lambda: ["bwrap", "socat"])
    with caplog.at_level(logging.WARNING):
        app = create_app(tmp_path / "db" / "m.db")
    assert any("bwrap and socat not found" in r.getMessage() for r in caplog.records)
    with TestClient(app) as c:
        assert c.get("/v1/health").json()["sandbox"]["missing"] == ["bwrap", "socat"]
        assert c.get("/v1/overview").json()["sandbox"]["ok"] is False


def test_no_warning_when_the_sandbox_can_run(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("MOSHPIT_BASH_SANDBOX", raising=False)
    monkeypatch.setattr(claude, "sandbox_missing", lambda: [])
    with caplog.at_level(logging.WARNING):
        create_app(tmp_path / "db" / "m.db")
    assert not any("sandbox" in r.getMessage().lower() for r in caplog.records)


def test_status_says_when_no_agent_run_can_start(monkeypatch):
    monkeypatch.delenv("MOSHPIT_BASH_SANDBOX", raising=False)
    monkeypatch.setattr(claude, "sandbox_missing", lambda: [])
    monkeypatch.setattr(sandbox, "available", lambda: (True, ""))
    monkeypatch.setattr(sandbox, "nested_available", lambda: (False, "the system refused"))

    s = claude.sandbox_status()

    assert not s["ok"] and s["enabled"] and not s["missing"]
    assert "the system refused" in s["message"] and "Project commands still run" in s["message"]
