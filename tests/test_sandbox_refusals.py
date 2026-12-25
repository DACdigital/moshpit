"""Refusals (spec 4.4): no bwrap means no project command and no agent, and the agent sandbox settings deny the network to localhost."""

import subprocess

import pytest
from fastapi.testclient import TestClient

from moshpit import mirror, sandbox
from moshpit.api import create_app
from moshpit.flow import takeover
from moshpit.workers import claude


@pytest.fixture(autouse=True)
def _sandbox_tools_present(monkeypatch):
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
    why = ("Allow bubblewrap to make its sandboxes (README, Linux sandbox), then restart moshpit. It cannot start one "
           "here: bwrap: No permissions")
    monkeypatch.setattr(sandbox, "available", lambda: (False, why))
    with pytest.raises(claude.SandboxUnavailable, match="Allow bubblewrap"):
        claude.sandbox_settings(())
    s = claude.sandbox_status()
    assert s["ok"] is False and "Allow bubblewrap" in s["message"] and "No agent run starts" in s["message"]


def test_the_ui_gets_the_reason_from_the_health_and_overview_routes(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "available", lambda: (False, "bubblewrap (bwrap) is not installed: no project command runs"))
    with TestClient(create_app(tmp_path / "m.db")) as c:
        assert "bubblewrap" in c.get("/v1/health").json()["sandbox"]["message"]
        assert "bubblewrap" in c.get("/v1/overview").json()["sandbox"]["message"]


def test_the_network_being_off_is_shown_but_does_not_stop_agents():
    s = claude.sandbox_status()
    assert s["ok"] is True  # agents and project tests still run
    assert s["notes"] == ["sandboxed network not available yet: setup commands and package installs do not run"]


# the reason, and for a refused user namespace one sentence of help ------------------------------------

SSH_HELP = "Over SSH, try a desktop terminal or tmux."


@pytest.mark.parametrize("stderr, helped", [
    ("bwrap: setting up uid map: Permission denied", True),
    ("bwrap: No permissions to create new namespace, likely because the kernel does not allow it", True),
    ("bwrap: Creating new namespace failed: Operation not permitted", True),
    ("bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted", True),
    ("bwrap: Can't mkdir /newroot: Read-only file system", False),
])
def test_a_refused_user_namespace_gets_one_sentence_of_help(monkeypatch, tmp_path, stderr, helped):
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: "/usr/bin/bwrap")
    monkeypatch.setattr(sandbox.neutral, "folder", lambda: str(tmp_path))
    monkeypatch.setattr(sandbox.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", stderr))
    monkeypatch.setattr(sandbox, "_probe", {})
    ok, why = sandbox.available()
    assert not ok and why.startswith("Allow bubblewrap")
    assert (SSH_HELP in why) is helped
    assert why.index("It cannot start one here:") > why.find(SSH_HELP)  # a run error is cut: the help comes first
    assert "/newroot" not in why


@pytest.mark.parametrize("message", [mirror.MESSAGES["no_sandbox"], takeover.MESSAGES["no_sandbox"]],
                         ids=["mirror", "takeover"])
def test_a_refused_read_without_a_sandbox_names_what_to_look_at(message):
    assert "bubblewrap is not installed or may not make its sandboxes (README, Linux sandbox)" in message
