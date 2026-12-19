"""The user-mode network of setup and deps: pasta only, IPv4 only, and it dies with moshpit. Shim tests run anywhere with
bwrap; the real-pasta tests run where pasta is installed (CI installs passt and a missing tool is a failure there)."""

import os
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from moshpit import sandbox
from tests.test_sandbox_network import need_user_net

pytestmark = pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap is not installed")


def _shim(tmp_path: Path, name: str, body: str) -> Path:
    d = tmp_path / f"shim-{name}"
    d.mkdir()
    p = d / name
    p.write_text(body)
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return d


def _alive(marker: str) -> list[str]:
    found = []
    for d in Path("/proc").iterdir():
        if d.name.isdigit():
            try:
                cmd = (d / "cmdline").read_bytes().decode(errors="ignore").replace("\0", " ")
            except OSError:
                continue
            if marker in cmd and str(os.getpid()) != d.name:
                found.append(f"{d.name}: {cmd[:120]}")
    return found


def _kill_moshpit_during_a_networked_run(tmp_path: Path, path_prefix: str = "") -> list[str]:
    """Start moshpit (a child python) on a networked command, SIGKILL it, and return what is still running."""
    marker = f"sleep 300.{secrets.randbelow(10**9):09d}"
    code = ("import sys;from moshpit import sandbox;"
            "sandbox.run_project_command(sys.argv[2], kind='deps', cwd=sys.argv[1], timeout=120, network='user')")
    work = tmp_path / "work"
    work.mkdir()
    env = {**os.environ, "PATH": f"{path_prefix}{os.environ['PATH']}"}
    p = subprocess.Popen([sys.executable, "-c", code, str(work), marker], start_new_session=True, env=env)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not any("sleep" in a and "bwrap" not in a for a in _alive(marker)):
        time.sleep(0.1)
    assert _alive(marker), "the networked command did not start"
    os.kill(p.pid, signal.SIGKILL)  # moshpit dies without cleanup
    p.wait()
    deadline = time.monotonic() + 20
    while _alive(marker) and time.monotonic() < deadline:
        time.sleep(0.1)
    left = _alive(marker)
    for a in left:  # do not leave it running if the test failed
        try:
            os.kill(int(a.split(":")[0]), signal.SIGKILL)
        except OSError:
            pass
    return left


# pasta only ------------------------------------------------------------------------------------------

def test_slirp4netns_is_not_a_fallback(tmp_path, monkeypatch):
    d = _shim(tmp_path, "slirp4netns", "#!/bin/sh\nexit 0\n")
    monkeypatch.setenv("PATH", f"{d}:{os.environ['PATH']}")  # pasta may sit next to bwrap: hide it by name, not by dir
    real = shutil.which
    monkeypatch.setattr(sandbox.shutil, "which",
                        lambda name, *a, **k: None if name == "pasta" else real(name, *a, **k))
    assert sandbox.user_net_tool() is None
    r = sandbox.run_project_command("echo ran > ran.txt", kind="deps", cwd=tmp_path, timeout=20, network="user")
    assert r.limit == "unavailable" and "pasta" in r.reason and "slirp" not in r.reason
    assert not (tmp_path / "ran.txt").exists()


def test_pasta_is_told_to_use_ipv4_only(tmp_path, monkeypatch):
    log = tmp_path / "pasta.args"
    d = _shim(tmp_path, "pasta", f'#!/bin/sh\necho "$@" > {log}\nwhile [ "$1" != "--" ]; do shift; done\nshift\nexec "$@"\n')
    monkeypatch.setenv("PATH", f"{d}:{os.environ['PATH']}")
    r = sandbox.run_project_command("echo hi", kind="setup", cwd=tmp_path, timeout=30, network="user")
    assert r.returncode == 0, r.output
    assert "-4" in log.read_text().split()


# dies with moshpit -----------------------------------------------------------------------------------

def test_a_pasta_that_does_not_exec_dies_with_moshpit(tmp_path):
    """A shim that runs bwrap as its child, as pasta does. SIGKILL of moshpit must take the shim, bwrap and the command."""
    d = _shim(tmp_path, "pasta", '#!/bin/sh\nwhile [ "$1" != "--" ]; do shift; done\nshift\n"$@"\n')
    left = _kill_moshpit_during_a_networked_run(tmp_path, f"{d}:")
    assert not left, left


def test_a_pasta_that_drops_the_parent_death_signal_still_dies_with_moshpit(tmp_path):
    """The kernel clears the parent-death signal when a binary changes its security domain on exec (an AppArmor profile
    for pasta, as on Ubuntu runners). A shim that clears it, then runs bwrap as its child, stands in for that."""
    body = ("#!/usr/bin/env python3\n"
            "import ctypes, subprocess, sys\n"
            "ctypes.CDLL(None).prctl(1, 0, 0, 0, 0)  # PR_SET_PDEATHSIG off\n"
            "a = sys.argv[1:]\n"
            "sys.exit(subprocess.run(a[a.index('--') + 1:]).returncode)\n")
    d = _shim(tmp_path, "pasta", body)
    left = _kill_moshpit_during_a_networked_run(tmp_path, f"{d}:")
    assert not left, left


def test_a_sandbox_that_outlives_its_pasta_dies_with_moshpit_too(tmp_path):
    """On a CI runner the real pasta died but bwrap and the command lived on. The shim clears the death signal and
    runs bwrap without its own --die-with-parent, so the death of pasta alone takes nothing else with it."""
    body = ("#!/usr/bin/env python3\n"
            "import ctypes, subprocess, sys\n"
            "ctypes.CDLL(None).prctl(1, 0, 0, 0, 0)\n"
            "a = sys.argv[1:]\n"
            "cmd = [x for x in a[a.index('--') + 1:] if x != '--die-with-parent']\n"
            "sys.exit(subprocess.run(cmd).returncode)\n")
    d = _shim(tmp_path, "pasta", body)
    left = _kill_moshpit_during_a_networked_run(tmp_path, f"{d}:")
    assert not left, left


def test_real_pasta_and_its_sandbox_die_with_moshpit(tmp_path):
    need_user_net()
    left = _kill_moshpit_during_a_networked_run(tmp_path)
    assert not left, left


# IPv6 ------------------------------------------------------------------------------------------------

def _host_ipv6() -> list[str]:
    """The host's own IPv6 addresses (global and unique-local; link-local needs a scope id), and ::1."""
    out = subprocess.run(["ip", "-6", "-o", "addr", "show"], capture_output=True, text=True).stdout
    addrs = []
    for line in out.splitlines():
        parts = line.split()
        if "inet6" in parts:
            a = parts[parts.index("inet6") + 1].split("/")[0]
            if not a.startswith("fe80") and a != "::1":
                addrs.append(a)
    return ["::1", *addrs]


def test_real_stack_cannot_reach_a_host_ipv6_listener_by_any_address(tmp_path):
    need_user_net()
    servers, targets = [], []
    for a in _host_ipv6():
        s = socket.socket(socket.AF_INET6)
        try:
            s.bind((a, 0))
        except OSError:
            s.close()
            continue
        s.listen(5)
        servers.append(s)
        targets.append((a, s.getsockname()[1]))
    if not targets:
        if os.environ.get("CI") == "true":
            pytest.fail("CI has no IPv6 address to test with: the IPv6 isolation is untested")
        pytest.skip("this host has no IPv6 at all")
    code = ("import socket\n"
            "for h,p in %r:\n try:\n  socket.create_connection((h,p),timeout=3).close();print('CONNECTED',h)\n"
            " except OSError:\n  print('refused',h)" % (targets,))
    r = sandbox.run_project_command(f"python3 -c \"{code}\"", kind="deps", cwd=tmp_path, timeout=90, network="user")
    for s in servers:
        s.close()
    assert "CONNECTED" not in r.stdout and r.stdout.count("refused") == len(targets), r.output
