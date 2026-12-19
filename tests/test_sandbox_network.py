"""Network for deps and setup: a user-mode stack (pasta, else slirp4netns) with the host loopback disabled, and a
fail-closed refusal when neither is installed. The real-network tests skip when no tool is installed, except in CI:
there a missing tool is a failure, so the isolation of installs is never silently untested."""

import asyncio
import os
import shutil
import socket
import stat

import pytest

from moshpit import sandbox
from moshpit.flow import deps
from moshpit.worktree import WorktreeError, WorktreeManager

pytestmark = pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap is not installed")


def have_tool() -> bool:
    return bool(shutil.which("pasta") or shutil.which("slirp4netns"))


def need_user_net():
    if have_tool():
        return
    if os.environ.get("CI") == "true":
        pytest.fail("CI must have pasta (apt install passt): without it the install isolation is untested")
    pytest.skip("neither pasta nor slirp4netns is installed here (CI installs passt and runs these tests)")


@pytest.fixture
def no_user_net(monkeypatch):
    real = shutil.which
    monkeypatch.setattr(sandbox.shutil, "which",
                        lambda name, *a, **k: None if name in ("pasta", "slirp4netns") else real(name, *a, **k))


@pytest.fixture
def fake_pasta(tmp_path, monkeypatch):
    """A shim named pasta: it records its options and runs the command after `--` unchanged. It tests the plumbing only;
    the real network behaviour is tested with the real tool."""
    d = tmp_path / "shim"
    d.mkdir()
    log = tmp_path / "pasta.args"
    shim = d / "pasta"
    shim.write_text(f'#!/bin/sh\necho "$@" > {log}\nwhile [ "$1" != "--" ]; do shift; done\nshift\nexec "$@"\n')
    shim.chmod(shim.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{d}:{os.environ['PATH']}")
    real = shutil.which
    monkeypatch.setattr(sandbox.shutil, "which", lambda name, *a, **k: str(shim) if name == "pasta" else
                        (None if name == "slirp4netns" else real(name, *a, **k)))
    return log


# fail closed -------------------------------------------------------------------------------------

def test_without_a_user_mode_tool_a_networked_command_does_not_run(tmp_path, no_user_net):
    r = sandbox.run_project_command("echo ran > ran.txt", kind="deps", cwd=tmp_path, timeout=20, network="user")
    assert r.limit == "unavailable" and r.returncode is None
    assert "pasta" in r.reason and "slirp4netns" in r.reason
    assert not (tmp_path / "ran.txt").exists()


def test_setup_does_not_run_without_the_tool_and_says_why(repo, no_user_net):
    with pytest.raises(WorktreeError, match="pasta"):
        WorktreeManager(repo, setup_command="touch ran.txt").create("T-1")
    assert not list(repo.glob(".worktrees/T-1/ran.txt"))


def test_deps_do_not_run_without_the_tool_and_say_why(tmp_path, no_user_net):
    ok, out = asyncio.run(deps.install(str(tmp_path), "httpx", "0.27.2"))
    assert ok is False and "pasta" in out and not (tmp_path / ".venv" / "bin").exists()


def test_only_setup_and_deps_may_ask_for_the_network(tmp_path):
    for kind in ("test", "merge_check", "acceptance", "mobile", "render"):
        with pytest.raises(ValueError):
            sandbox.run_project_command("true", kind=kind, cwd=tmp_path, timeout=5, network="user")


# plumbing, with a shim --------------------------------------------------------------------------------

def test_pasta_is_started_without_any_host_loopback_mapping(tmp_path, fake_pasta):
    r = sandbox.run_project_command("echo hi", kind="setup", cwd=tmp_path, timeout=30, network="user")
    assert r.returncode == 0 and r.stdout.strip() == "hi", r.output
    args = fake_pasta.read_text().split()
    assert "--config-net" in args and "--no-map-gw" in args
    assert "--map-host-loopback" not in args
    for flag in ("-t", "-u", "-T", "-U"):  # no port is forwarded into or out of the sandbox
        assert args[args.index(flag) + 1] == "none"
    # the exact options: a change here is a change of what a project's install can reach
    expected = ["--config-net", "--no-map-gw", "-t", "none", "-u", "none", "-T", "none", "-U", "none",
                "--address", "10.0.2.15", "--netmask", "255.255.255.0", "--gateway", "10.0.2.2",
                "--dns-forward", "10.0.2.3", "--"]
    assert args[:len(expected)] == expected


def test_slirp4netns_is_started_with_the_host_loopback_disabled(tmp_path, monkeypatch):
    """A shim named slirp4netns (no pasta): it records its options and says it is ready. bwrap is real."""
    d = tmp_path / "shim"
    d.mkdir()
    log = tmp_path / "slirp.args"
    shim = d / "slirp4netns"
    shim.write_text(f'#!/bin/sh\necho "$@" > {log}\nwhile [ $# -gt 0 ]; do\n  if [ "$1" = "--ready-fd" ]; then echo r >&$2; fi\n'
                    "  shift\ndone\nsleep 30\n")
    shim.chmod(shim.stat().st_mode | stat.S_IEXEC)
    real = shutil.which
    monkeypatch.setattr(sandbox.shutil, "which", lambda name, *a, **k: str(shim) if name == "slirp4netns" else
                        (None if name == "pasta" else real(name, *a, **k)))
    r = sandbox.run_project_command("echo hi", kind="deps", cwd=tmp_path, timeout=60, network="user")
    assert r.returncode == 0 and r.stdout.strip() == "hi", r.output
    args = log.read_text().split()
    assert "--disable-host-loopback" in args and "--configure" in args and args[-1] == "tap0"
    assert "--enable-ipv6" not in args and "-p" not in args and "--api-socket" not in args  # nothing forwarded in


def test_a_networked_sandbox_is_the_same_sandbox(tmp_path, fake_pasta, monkeypatch):
    """Same file hiding and env as the others: only the network differs."""
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_x").write_text("FAKE-KEY")
    wt = home / "wt"
    wt.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GH_TOKEN", "FAKE-TOKEN")
    r = sandbox.run_project_command(f"cat {home}/.ssh/id_x 2>&1; env", kind="deps", cwd=wt, timeout=30, network="user")
    assert "FAKE-KEY" not in r.output and "FAKE-TOKEN" not in r.output and "GH_TOKEN" not in r.output


# the real tool ---------------------------------------------------------------------------------------

def _host_ip() -> str | None:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))  # no packet is sent: this only picks the outgoing interface
        ip = s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()
    return None if ip.startswith("127.") else ip


def test_ci_has_a_user_mode_network_tool():
    need_user_net()


def test_the_real_stack_cannot_reach_a_host_loopback_listener_by_any_address(tmp_path):
    """The host listens on 127.0.0.1 only (like moshpit). A deps command tries 127.0.0.1, the gateway address of the
    user-mode network and the host's own non-loopback address: none may connect."""
    need_user_net()
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    srv.settimeout(0.5)
    port = srv.getsockname()[1]
    targets = ["127.0.0.1", "10.0.2.2", "10.0.2.3", "10.0.2.15"] + ([_host_ip()] if _host_ip() else [])
    code = ("import socket\n"
            "for h in %r:\n try:\n  socket.create_connection((h,%d),timeout=3).close();print('CONNECTED',h)\n"
            " except OSError:\n  print('refused',h)" % (targets, port))
    r = sandbox.run_project_command(f"python3 -c \"{code}\"", kind="deps", cwd=tmp_path, timeout=90, network="user")
    assert "CONNECTED" not in r.stdout and r.stdout.count("refused") == len(targets), r.output
    try:
        srv.accept()
        accepted = True
    except OSError:
        accepted = False
    srv.close()
    assert not accepted


def test_the_real_stack_reaches_a_host_address_but_never_the_host_loopback(tmp_path):
    need_user_net()
    ip = _host_ip()
    if not ip:
        pytest.skip("this host has no non-loopback address to stand in for a registry")
    srv = socket.socket()
    srv.bind(("0.0.0.0", 0))
    srv.listen(5)
    port = srv.getsockname()[1]
    code = ("import socket\n"
            "def go(h):\n try:\n  socket.create_connection((h,%d),timeout=5).close();return 'OK'\n"
            " except OSError:\n  return 'NO'\n"
            "print('lan',go('%s'));print('loopback',go('127.0.0.1'))" % (port, ip))
    r = sandbox.run_project_command(f"python3 -c \"{code}\"", kind="deps", cwd=tmp_path, timeout=60, network="user")
    srv.close()
    assert "lan OK" in r.stdout, r.output  # the user-mode network reaches the outside
    assert "loopback NO" in r.stdout, r.output  # and never the host's own loopback
