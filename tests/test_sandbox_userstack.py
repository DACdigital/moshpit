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
from pathlib import Path

import pytest

from moshpit import sandbox
from tests.test_sandbox_network import need_user_net
from tests.waiting import until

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


def _wait_gone(marker: str, wait_s: float = 20) -> None:
    """Wait until no process matches `marker`; on a timeout the caller reads what is left and fails with it."""
    try:
        until(lambda: not _alive(marker), "the marked process is gone", wait_s=wait_s)
    except AssertionError:
        pass


def _kill_moshpit_during_a_networked_run(tmp_path: Path, path_prefix: str = "") -> list[str]:
    """Start moshpit (a child python) on a networked command, SIGKILL it, and return what is still running."""
    marker = f"sleep 300.{secrets.randbelow(10**9):09d}"
    code = ("import sys;from moshpit import sandbox;"
            "sandbox.run_project_command(sys.argv[2], kind='deps', cwd=sys.argv[1], timeout=120, network='user')")
    work = tmp_path / "work"
    work.mkdir()
    env = {**os.environ, "PATH": f"{path_prefix}{os.environ['PATH']}"}
    p = subprocess.Popen([sys.executable, "-c", code, str(work), marker], start_new_session=True, env=env)
    try:
        until(lambda: any("sleep" in a and "bwrap" not in a for a in _alive(marker)),
              "the networked command started", wait_s=30)
    except AssertionError:
        pass
    assert _alive(marker), "the networked command did not start"
    os.kill(p.pid, signal.SIGKILL)  # moshpit dies without cleanup
    p.wait()
    _wait_gone(marker)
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
            "sys.exit(subprocess.run(a[a.index('--') + 1:], close_fds=False).returncode)\n")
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
            "sys.exit(subprocess.run(cmd, close_fds=False).returncode)\n")
    d = _shim(tmp_path, "pasta", body)
    left = _kill_moshpit_during_a_networked_run(tmp_path, f"{d}:")
    assert not left, left


def test_a_sandbox_whose_pasta_keeps_the_death_signal_dies_with_moshpit(tmp_path):
    """The death signal kills pasta first, and bwrap's own --die-with-parent does not fire. Nothing may be left."""
    d = _shim(tmp_path, "pasta", _py_shim(strip=True))
    left = _kill_moshpit_during_a_networked_run(tmp_path, f"{d}:")
    assert not left, left


# the lifecycle, state by state --------------------------------------------------------------------------------------
# States: the watcher starting, pasta starting, pasta up (bwrap not yet), bwrap up, the command running, pasta dead.
# moshpit is SIGKILLed in each, and no process of the sandbox may survive.

def _py_shim(*, clear: bool = False, strip: bool = False, pidfile: Path | None = None, detach: bool = False) -> str:
    """A python pasta. `clear`: drop the parent-death signal. `strip`: run bwrap without --die-with-parent.
    `pidfile`: SIGKILL moshpit (its pid is in that file) before bwrap starts, or with `detach` after it started.
    `detach`: start bwrap in a new session and exit at once, so pasta dies before its sandbox."""
    lines = ["#!/usr/bin/env python3", "import ctypes, os, subprocess, sys, time"]
    if clear:
        lines.append("ctypes.CDLL(None).prctl(1, 0, 0, 0, 0)")
    kill = f"os.kill(int(open({str(pidfile)!r}).read()), 9)" if pidfile else ""
    lines += ["a = sys.argv[1:]", "cmd = a[a.index('--') + 1:]"]
    if strip:
        lines.append("cmd = [x for x in cmd if x != '--die-with-parent']")
    # close_fds=False: like pasta, the shim hands bwrap the bind fds it inherited
    if detach:
        lines += ["subprocess.Popen(cmd, start_new_session=True, close_fds=False)", "time.sleep(1)", kill,
                  "sys.exit(0)"]
    else:
        lines += [kill, "time.sleep(0.5)" if kill else "",
                  "sys.exit(subprocess.run(cmd, close_fds=False).returncode)"]
    return "\n".join(line for line in lines if line) + "\n"


# The test hook of the startup window: moshpit dies `delay` seconds after the first process of the run has started,
# before it starts anything else (with a delay, a pasta that clears its death signal has done so by then).
_DIE_AFTER_FIRST_START = ("import time\n"
                          "real = sandbox.subprocess.Popen\n"
                          "def popen(*a, **k):\n"
                          "    p = real(*a, **k)\n"
                          "    time.sleep(%s)\n"
                          "    os.kill(os.getpid(), 9)\n"
                          "    return p\n"
                          "sandbox.subprocess.Popen = popen\n")


def _moshpit_run(tmp_path: Path, shim: str, hook: str = "", cmd: str = "") -> tuple[int, list[str], str]:
    """Run moshpit (a child python) on a networked command through the shim pasta, wait for moshpit to end however it
    ends, then for the sandbox to go away. Returns moshpit's exit code, what is still running, and its output."""
    marker = f"sleep 300.{secrets.randbelow(10**9):09d}"
    d = _shim(tmp_path, "pasta", shim)
    work = tmp_path / "work"
    work.mkdir()
    code = ("import os, sys\nfrom moshpit import sandbox\n"
            "with open(sys.argv[3], 'w') as f:\n    f.write(str(os.getpid()))\n"
            "sandbox.available()\n" + hook +
            "r = sandbox.run_project_command(sys.argv[2], kind='deps', cwd=sys.argv[1], timeout=60, network='user')\n"
            "print('RESULT', r.returncode, r.limit)\n")
    env = {**os.environ, "PATH": f"{d}:{os.environ['PATH']}"}
    p = subprocess.Popen([sys.executable, "-c", code, str(work), cmd or marker, str(tmp_path / "moshpit.pid")],
                         start_new_session=True, env=env, stdout=subprocess.PIPE, text=True)
    out, _ = p.communicate(timeout=90)
    _wait_gone(marker)
    left = _alive(marker)
    for a in left:
        try:
            os.kill(int(a.split(":")[0]), signal.SIGKILL)
        except OSError:
            pass
    return p.returncode, left, out


@pytest.mark.parametrize("delay", [0, 1])
@pytest.mark.parametrize("clear,strip", [(False, False), (True, False), (False, True), (True, True)])
def test_moshpit_dies_in_the_startup_window(tmp_path, clear, strip, delay):
    hook = _DIE_AFTER_FIRST_START % delay
    code, left, _ = _moshpit_run(tmp_path, _py_shim(clear=clear, strip=strip), hook=hook)
    assert code == -signal.SIGKILL
    assert not left, left


@pytest.mark.parametrize("clear,strip", [(False, False), (True, True)])
def test_moshpit_dies_after_pasta_started_and_before_bwrap(tmp_path, clear, strip):
    code, left, _ = _moshpit_run(tmp_path, _py_shim(clear=clear, strip=strip, pidfile=tmp_path / "moshpit.pid"))
    assert code == -signal.SIGKILL
    assert not left, left


@pytest.mark.parametrize("clear", [False, True])
def test_moshpit_dies_after_pasta_died_and_left_its_sandbox(tmp_path, clear):
    shim = _py_shim(clear=clear, strip=True, detach=True, pidfile=tmp_path / "moshpit.pid")
    code, left, _ = _moshpit_run(tmp_path, shim)
    assert code == -signal.SIGKILL
    assert not left, left


def test_pasta_that_dies_first_leaves_nothing_after_the_run(tmp_path):
    """moshpit stays alive: pasta exits and leaves its sandbox behind. The run must not leave it running."""
    code, left, out = _moshpit_run(tmp_path, _py_shim(strip=True, detach=True))
    assert code == 0 and "RESULT 0 None" in out, out
    assert not left, left


def test_the_exit_code_of_the_command_comes_back_through_the_watcher(tmp_path):
    code, left, out = _moshpit_run(tmp_path, _py_shim(), cmd="exit 3")
    assert code == 0 and "RESULT 3 None" in out, out


def test_a_networked_timeout_leaves_nothing(tmp_path, monkeypatch):
    marker = f"sleep 300.{secrets.randbelow(10**9):09d}"
    d = _shim(tmp_path, "pasta", _py_shim(clear=True, strip=True))
    monkeypatch.setenv("PATH", f"{d}:{os.environ['PATH']}")
    r = sandbox.run_project_command(marker, kind="deps", cwd=tmp_path, timeout=3, network="user")
    assert r.limit == "timeout"
    _wait_gone(marker)
    left = _alive(marker)
    for a in left:
        try:
            os.kill(int(a.split(":")[0]), signal.SIGKILL)
        except OSError:
            pass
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
