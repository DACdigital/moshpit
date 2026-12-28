"""Two sandboxes beside each other (sandbox.run_beside): a private loopback, and nothing else of one in the other."""

import contextlib
import io
import json
import os
import shutil
import socket
import sys
import tempfile
from pathlib import Path

import pytest

from moshpit import neutral, sandbox
from moshpit.flow import mobilecheck
from tests.open_files import nothing_new_left_open
from tests.waiting import until

# The app writes down what it can see from where it runs, then serves.
APP = """
import json, os, sys
seen = []
for pid in [p for p in os.listdir("/proc") if p.isdigit()]:
    try:
        seen.append(open(f"/proc/{pid}/cmdline", "rb").read().decode(errors="replace"))
    except OSError:
        pass
fds = {}
for fd in os.listdir("/proc/self/fd"):
    try:
        fds[fd] = os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        pass
status = open("/proc/self/status").read()
routed = {line.split()[0] for line in open("/proc/net/route").readlines()[1:]}
routed |= {line.split()[-1] for line in open("/proc/net/ipv6_route")}  # a tunnel module's interface has no route
with open("seen.json", "w") as f:
    json.dump({"processes": seen, "fds": fds, "caps": status.split("CapEff:")[1].split()[0],
               "routed": sorted(routed - {"lo"}), "moshpit": os.path.exists(sys.argv[2])}, f)
import http.server
http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), http.server.SimpleHTTPRequestHandler).serve_forever()
"""


def test_the_app_sees_only_its_own_processes_and_descriptors(tmp_path, monkeypatch, real_home):
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "app.py").write_text(APP)
    monkeypatch.setattr(mobilecheck, "find_chrome", lambda: shutil.which("true"))  # no browser: the check says so
    spec = {"start": ["python3", "app.py", "{port}", sandbox.__file__],  # a file of moshpit's own source
            "config": {"url": "http://127.0.0.1:{port}/", "paths": ["/"]}, "viewports": ["phone"]}
    r = mobilecheck.run_project(spec, wt, timeout=30)
    assert r["status"] == "skipped" and "the browser did not start" in r["message"], r
    seen = json.loads((wt / "seen.json").read_text())
    assert not [line for line in seen["processes"] if "mobilecheck" in line]
    assert seen["fds"]["0"] == "/dev/null" and set(seen["fds"]) == {"0", "1", "2"}, seen["fds"]
    assert seen["routed"] == [] and int(seen["caps"], 16) == 0
    assert seen["moshpit"] is False  # moshpit's trees are bound for the checker alone


@pytest.mark.parametrize("output", [
    "", "not json", "[]", '{"status": "pass", "message": "", "findings": []}',
    '{"status": "pass", "message": "", "findings": [], "nonce": "other"}',
    '{"status": "ok", "message": "", "findings": [], "nonce": "NONCE"}',
    '{"status": "pass", "findings": [], "nonce": "NONCE"}',
    '{"status": "pass", "message": "", "findings": {}, "nonce": "NONCE"}',
    '{"status": "pass", "message": "", "findings": ["x"], "nonce": "NONCE"}',
    *(json.dumps({"status": "fail", "message": "m", "nonce": "NONCE",
                  "findings": [{k: "v" for k in ("url", "kind", "where", "detail") if k != missing}]})
      for missing in ("url", "kind", "where", "detail")),
    '{"status": "pass", "message": "", "findings": [], "nonce": "NONCE"}\n{}',
    '{}\n{"status": "pass", "message": "", "findings": [], "nonce": "NONCE"}',
])
def test_only_one_result_of_this_run_in_the_right_shape_is_taken(tmp_path, monkeypatch, output):
    def answer(*args, input_data, **kw):
        return sandbox.RunResult(0, output.replace("NONCE", json.loads(input_data)["nonce"]))

    monkeypatch.setattr(mobilecheck.sandbox, "run_beside", answer)
    monkeypatch.setattr(mobilecheck, "find_chrome", lambda: "/bin/true")
    r = mobilecheck.run_project({"start": ["true"], "config": {"url": "http://127.0.0.1:{port}/"},
                                 "viewports": ["phone"]}, tmp_path)
    assert r["status"] == "fail" and "script failed" in r["message"], r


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
                              kind="mobile", cwd=cwd, timeout=timeout, check_ro=sandbox.python_runtime())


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
        kw["app_ro"] = [tmp_path / "link"]
    else:
        monkeypatch.setattr(neutral, "_data_dir", tmp_path / "link" / "data")
        (tmp_path / "link" / "data").mkdir()
        (tmp_path / "link" / "data" / "neutral").write_text("")  # a file where the folder should be
    with nothing_new_left_open():
        try:
            r = sandbox.run_beside(["true"], ["true"], started.append, **kw)
        except ValueError as e:
            assert why == "kind" and "unknown project command kind" in str(e)
        else:
            assert why != "kind" and r.limit == "unavailable" and r.reason, r
    assert not started


def _drive(check: str, timeout: float = 30, app: str | None = None):
    """The driver with plain programs for the two sandboxes."""
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    serve = f"import http.server as h; h.ThreadingHTTPServer(('127.0.0.1', {port}), h.SimpleHTTPRequestHandler).serve_forever()"
    mobilecheck.drive({"app": [sys.executable, "-c", app or serve], "check": [sys.executable, "-c", check],
                       "app_fds": [], "check_fds": [], "base": f"http://127.0.0.1:{port}/", "nonce": "n",
                       "urls": [], "viewports": [], "chrome": "", "timeout": timeout})


LINE = """print('{"status": "pass", "message": "", "findings": [], "nonce": "n"}', flush=True)\n"""


def test_a_check_that_ran_out_of_time_says_so(capsys):
    _drive(LINE + "import time; time.sleep(600)", timeout=3)
    res = json.loads(capsys.readouterr().out)
    assert res["status"] == "fail" and res["nonce"] == "n" and res["findings"] == []
    assert res["message"] == "the mobile check timed out after 3s; 0 of 0 page checks finished"


@pytest.mark.parametrize("then, said", [
    ("raise SystemExit(3)", "exit code 3"),
    ("import sys; sys.stderr.write('it broke\\n'); raise SystemExit(1)", "it broke"),
    (f"print('x' * {sandbox.DEFAULT_MAX_OUTPUT + 1})", "output over"),
])
def test_the_line_of_a_check_that_did_not_end_by_itself_does_not_count(capsys, then, said):
    _drive(LINE + then)
    out = capsys.readouterr()
    assert not out.out and said in out.err.splitlines()[-1], out.err[-300:]


def test_the_output_of_the_app_goes_to_no_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    app = ("import os\nfor _ in range(5000): print('x' * 1000)\n"
           "print('files:', os.listdir(os.environ['TMPDIR'])); print('the end'); raise SystemExit(1)")
    _drive("pass", app=app)
    message = json.loads(capsys.readouterr().out)["message"]
    assert message.endswith("files: []\nthe end") and len(message) < 3200, message[-300:]


def test_only_the_tail_of_the_output_of_the_app_is_kept():
    tail = bytearray()
    mobilecheck.keep_tail(io.BytesIO(b"a" * 1_000_000 + b"the end"), tail)
    assert len(tail) == mobilecheck.LOG_BYTES and tail.endswith(b"the end")


def test_the_app_is_stopped_when_the_check_has_ended(tmp_path):
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    app = (f"import os, http.server as h; open({str(tmp_path / 'pid')!r}, 'w').write(str(os.getpid())); "
           f"h.ThreadingHTTPServer(('127.0.0.1', {port}), h.SimpleHTTPRequestHandler).serve_forever()")
    mobilecheck.drive({"app": [sys.executable, "-c", app], "check": [sys.executable, "-c", "pass"], "app_fds": [],
                       "check_fds": [], "base": f"http://127.0.0.1:{port}/", "nonce": "n", "urls": [], "viewports": [],
                       "chrome": "", "timeout": 30})
    pid = int((tmp_path / "pid").read_text())
    try:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, 9)


def test_out_of_time_only_the_progress_of_this_run_in_the_right_shape_counts(capsys):
    good = {"url": "u", "kind": "k", "where": "w", "detail": "d", "viewport": "phone"}
    said = [{"nonce": "n", "done": "u", "findings": [good]}, {"nonce": "other", "done": "u", "findings": [good]},
            {"nonce": "n", "done": "u", "findings": [{"url": "u"}]}, {"nonce": "n", "findings": [good]}, ["x"]]
    lines = [json.dumps(line) for line in said] + ["noise", "{"]
    _drive(f"import sys, time; sys.stderr.write({chr(10).join(lines) + chr(10)!r}); sys.stderr.flush(); time.sleep(600)",
           timeout=3)
    res = json.loads(capsys.readouterr().out)
    assert res["findings"] == [good] and "; 1 of 0 page checks finished" in res["message"], res


def test_progress_lines_are_not_the_error_of_a_check_that_broke(capsys):
    line = json.dumps({"nonce": "n", "done": "u", "findings": []})
    _drive(f"import sys; sys.stderr.write({line + chr(10)!r}); raise SystemExit(1)")
    assert capsys.readouterr().err.splitlines()[-1] == "exit code 1"


def test_the_message_of_a_missing_start_program_is_cut(capsys):
    _drive("raise SystemExit(9)", app="import sys; sys.stdout.write('bwrap: execvp ' + 'p' * 5000 + ': gone\\n')")
    res = json.loads(capsys.readouterr().out)
    assert res["message"].startswith("the program pppp") and len(res["message"]) <= 3000, len(res["message"])


def test_an_app_that_still_runs_is_not_called_a_missing_program(capsys, monkeypatch):
    monkeypatch.setattr(mobilecheck, "START_WAIT_S", 2)
    _drive("raise SystemExit(9)", app="import time; print('bwrap: execvp p: gone', flush=True); time.sleep(600)")
    res = json.loads(capsys.readouterr().out)
    assert res["start_failed"] and "did not answer within 2s" in res["message"], res["message"]
    assert "bwrap: execvp p: gone" in res["message"] and "could not start" not in res["message"]
