"""Two sandboxes beside each other (sandbox.run_beside): a private loopback, and nothing else of one in the other."""

import contextlib
import json
import os
import socket
import sys
from pathlib import Path

import pytest

from moshpit import neutral, sandbox
from tests.waiting import until

# Stands for moshpit's launcher: it starts the app's sandbox, then the check's, and stops the app.
LAUNCH = """
import json, subprocess, sys
job = json.loads(sys.argv[1])
app = subprocess.Popen(job["app"], pass_fds=job["app_fds"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
try:
    sys.exit(subprocess.run(job["check"], pass_fds=job["check_fds"]).returncode)
finally:
    app.kill()
"""


def _beside(app, check, cwd, timeout=30):
    return sandbox.run_beside(app, check, lambda job: [sys.executable, "-I", "-c", LAUNCH, json.dumps(job)],
                              kind="mobile", cwd=cwd, timeout=timeout, ro=sandbox.python_runtime())


def test_the_check_reaches_the_app_and_shares_nothing_else_with_it(tmp_path, real_home):
    app = "echo in-app-tmp > /tmp/mine; echo page > page; exec python3 -m http.server 8765 --bind 127.0.0.1"
    check = """
import os, time, urllib.request
for _ in range(600):
    try:
        print(urllib.request.urlopen("http://127.0.0.1:8765/page", timeout=2).read().decode().strip())
        break
    except OSError:
        time.sleep(0.05)
print("app-tmp", os.path.exists("/tmp/mine"))
print("app-seen", any(b"-m\\x00http.server" in open(f"/proc/{p}/cmdline", "rb").read() for p in os.listdir("/proc")
                      if p.isdigit() and int(p) != os.getpid()))
try:
    open("from-check", "w")
    print("worktree writable")
except OSError:
    print("worktree read-only")
"""
    r = _beside(["sh", "-c", app], ["python3", "-c", check], tmp_path)
    assert r.stdout.split("\n")[:4] == ["page", "app-tmp False", "app-seen False", "worktree read-only"], r


def _processes_in(folder) -> list[int]:
    found = []
    for d in Path("/proc").iterdir():
        with contextlib.suppress(OSError):
            if d.name.isdigit() and Path(os.readlink(d / "cwd")).is_relative_to(folder):
                found.append(int(d.name))
    return found


def test_nothing_is_left_of_the_two_sandboxes_at_the_time_limit(tmp_path, real_home):
    r = _beside(["sh", "-c", "setsid sleep 600 & exec sleep 600"], ["sleep", "600"], tmp_path, timeout=3)
    assert r.limit == "timeout"
    until(lambda: not _processes_in(tmp_path.resolve()), "every process of the two sandboxes to end")


# The interfaces that have a route, and whether a port of the host is out of reach. A machine with tunnel modules
# loaded puts a tunnel interface with no route into every new network.
LOOK = """
import socket
routed = {line.split()[0] for line in open("/proc/net/route").readlines()[1:]}
routed |= {line.split()[-1] for line in open("/proc/net/ipv6_route")}
print(sorted(routed - {"lo"}), socket.socket().connect_ex(("127.0.0.1", %d)) != 0)
"""


def test_both_sandboxes_are_off_the_host_network(tmp_path, real_home):
    with socket.create_server(("127.0.0.1", 0)) as host:
        look = LOOK % host.getsockname()[1]
        check = f"import os, time\nwhile not os.path.exists('seen'): time.sleep(0.05)\nprint(open('seen').read(), end='')\n{look}"
        r = _beside(["sh", "-c", 'python3 -c "$0" > part; mv part seen', look], ["python3", "-c", check], tmp_path)
    assert r.stdout.split("\n")[:2] == ["[] True"] * 2, r


@pytest.mark.parametrize("why", ["kind", "no sandbox", "bind", "neutral folder"])
def test_what_is_refused_starts_nothing_and_leaves_nothing_open(tmp_path, monkeypatch, real_home, why):
    assert sandbox.available() == (True, "")  # probed once, before anything here is broken
    wt = tmp_path / "wt"
    wt.mkdir()
    (tmp_path / "link").symlink_to(wt)
    started = []
    kw = {"kind": "mobile", "cwd": wt, "timeout": 30}
    if why == "kind":
        kw["kind"] = "nothing"
    elif why == "no sandbox":
        monkeypatch.setattr(sandbox, "available", lambda: (False, "no sandbox here"))
    elif why == "bind":
        kw["ro"] = [tmp_path / "link"]
    else:
        monkeypatch.setattr(neutral, "_data_dir", tmp_path / "link" / "data")
        (tmp_path / "link" / "data").mkdir()
        (tmp_path / "link" / "data" / "neutral").write_text("")  # a file where the folder should be
    before = len(os.listdir("/proc/self/fd"))
    try:
        r = sandbox.run_beside(["true"], ["true"], started.append, **kw)
    except ValueError as e:
        assert why == "kind" and "unknown project command kind" in str(e)
    else:
        assert why != "kind" and r.limit == "unavailable" and r.reason, r
    assert not started and len(os.listdir("/proc/self/fd")) == before
