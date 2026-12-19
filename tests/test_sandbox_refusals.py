"""Refusals (spec 4.4): no bwrap means no project command and no agent, the Bash sandbox switch refuses forge mode, and
the agent sandbox settings deny the network to localhost."""

import pytest
from fastapi.testclient import TestClient

from moshpit import sandbox
from moshpit.api import create_app
from moshpit.workers import claude


@pytest.fixture(autouse=True)
def _sandbox_on(monkeypatch):
    monkeypatch.delenv("MOSHPIT_BASH_SANDBOX", raising=False)
    monkeypatch.setattr(claude, "sandbox_missing", lambda: [])


# agent sandbox settings: no network to localhost ---------------------------------------------------------

LOOPBACK = ("127.0.0.1", "localhost", "::1", "[::1]", "0.0.0.0", "*", "*.localhost", "127.0.0.2")


def test_the_agent_sandbox_settings_deny_localhost():
    settings, _ = claude.sandbox_settings(())
    net = settings["network"]
    assert not any(d in LOOPBACK or d.startswith("127.") for d in net["allowedDomains"])
    assert net["allowLocalBinding"] is False and net["allowUnixSockets"] == []


def test_a_project_cannot_add_localhost_to_the_agent_hosts():
    """The per-project host list is data a project controls: loopback names in it are dropped, not passed on."""
    settings, _ = claude.sandbox_settings((), ("pypi.org", "localhost", "127.0.0.1", "::1", "*", "0.0.0.0", "ok.example"))
    assert settings["network"]["allowedDomains"] == ["pypi.org", "ok.example"]


# no bwrap: no project command, no agent, and the UI says why ------------------------------------------

def test_without_bwrap_no_agent_starts(monkeypatch):
    monkeypatch.setattr(claude, "sandbox_missing", lambda: ["bwrap"])
    with pytest.raises(claude.SandboxUnavailable, match="bwrap"):
        claude.sandbox_settings(())


def test_user_namespaces_off_means_no_agent_and_no_project_command_and_the_status_says_so(monkeypatch):
    why = "bubblewrap cannot start a sandbox here (are unprivileged user namespaces off?): bwrap: No permissions"
    monkeypatch.setattr(sandbox, "available", lambda: (False, why))
    with pytest.raises(claude.SandboxUnavailable, match="user namespaces"):
        claude.sandbox_settings(())
    s = claude.sandbox_status()
    assert s["ok"] is False and "user namespaces" in s["message"] and "No agent run starts" in s["message"]


def test_the_ui_gets_the_reason_from_the_health_and_overview_routes(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "available", lambda: (False, "bubblewrap (bwrap) is not installed: no project command runs"))
    with TestClient(create_app(tmp_path / "m.db")) as c:
        assert "bubblewrap" in c.get("/v1/health").json()["sandbox"]["message"]
        assert "bubblewrap" in c.get("/v1/overview").json()["sandbox"]["message"]


def test_a_missing_user_mode_network_tool_is_shown_but_does_not_stop_agents(monkeypatch):
    monkeypatch.setattr(sandbox, "user_net_tool", lambda: None)
    s = claude.sandbox_status()
    assert s["ok"] is True  # agents and project tests still run
    assert any("pasta" in n and "slirp4netns" in n for n in s["notes"])
    monkeypatch.setattr(sandbox, "user_net_tool", lambda: ("pasta", "/usr/bin/pasta"))
    assert claude.sandbox_status()["notes"] == []


# the switch is dev-only: it refuses forge mode ----------------------------------------------------------

def test_forge_mode_is_allowed_with_the_sandbox_on():
    assert claude.forge_mode_refusal() is None


def test_forge_mode_is_refused_when_the_sandbox_is_off(monkeypatch):
    monkeypatch.setenv("MOSHPIT_BASH_SANDBOX", "0")
    why = claude.forge_mode_refusal()
    assert why and "forge mode" in why.lower() and "MOSHPIT_BASH_SANDBOX=0" in why


def test_every_project_shows_a_blocking_warning_when_the_sandbox_is_off(tmp_path, monkeypatch, repo):
    monkeypatch.setenv("MOSHPIT_BASH_SANDBOX", "0")
    with TestClient(create_app(tmp_path / "m.db")) as c:
        pid = c.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}).json()["id"]
        detail = c.get(f"/v1/projects/{pid}").json()
        assert any("forge mode" in w.lower() for w in detail["blocking_warnings"])
        row = next(p for p in c.get("/v1/overview").json()["projects"] if p["id"] == pid)
        assert row["blocking_warnings"] == detail["blocking_warnings"]
    monkeypatch.delenv("MOSHPIT_BASH_SANDBOX")
    with TestClient(create_app(tmp_path / "m.db")) as c:
        assert c.get(f"/v1/projects/{pid}").json()["blocking_warnings"] == []
