"""The long-lived pair of sandboxes (sandbox.start_beside): a box for the app and one for the browser. Each has its own
read-only trees and hidden paths, they share a private loopback, and nothing of either is left once the pair ended."""

import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import pytest

from moshpit import neutral, sandbox
from tests.open_files import nothing_new_left_open
from tests.waiting import until

pytestmark = pytest.mark.usefixtures("real_home")

# Stands for the browser box: it runs each line it gets as Python and answers with one line of JSON.
ANSWER = """
import json, sys
for line in sys.stdin:
    try:
        said = eval(json.loads(line))
    except Exception as e:
        said = "error " + type(e).__name__
    print(json.dumps(said), flush=True)
"""
ANSWERS = ["python3", "-c", ANSWER]
SLEEPS = ["sleep", "600"]


def ask(pair, code: str):
    pair.send((json.dumps(code) + "\n").encode(), timeout=20)
    return json.loads(pair.read_line(100_000, timeout=20))


def ends(call):
    """`call()` on a thread of its own: one that never comes back fails the test, not the whole run's time limit."""
    done = []

    def run():
        try:
            done.append((call(), None))
        except BaseException as e:  # given to the test below
            done.append((None, e))

    threading.Thread(target=run, daemon=True).start()
    until(lambda: done, "the call to come back")
    value, error = done[0]
    if error:
        raise error
    return value


def ask_box(pair, expression: str):
    """`expression` where `os` is imported."""
    return ask(pair, f"(lambda os: {expression})(__import__('os'))")


@pytest.fixture
def wt(tmp_path):
    folder = tmp_path / "wt"
    folder.mkdir()
    (folder / "source.txt").write_text("project")
    return folder


@pytest.fixture
def start(wt):
    pairs = []

    def make(app=SLEEPS, browser=ANSWERS, **kw):
        pairs.append(sandbox.start_beside(app, browser, cwd=wt, kind="mobile", **kw))
        return pairs[-1]

    yield make
    for pair in pairs:
        pair.close()


def _running(marker: str) -> list[int]:
    """The processes of this computer with `marker` in their command line."""
    found = []
    for d in Path("/proc").iterdir():
        with contextlib.suppress(OSError):
            if d.name.isdigit() and marker.encode() in (d / "cmdline").read_bytes():
                found.append(int(d.name))
    return found


def _working_in(folder) -> list[int]:
    found = []
    for d in Path("/proc").iterdir():
        with contextlib.suppress(OSError):
            if d.name.isdigit() and Path(os.readlink(d / "cwd")).is_relative_to(folder):
                found.append(int(d.name))
    return found


# the two boxes ---------------------------------------------------------------------------------------

def test_the_browser_box_reaches_the_app_and_cannot_read_the_project(start, wt):
    pair = start(["python3", "-m", "http.server", "8765", "--bind", "127.0.0.1"])
    fetch = "__import__('urllib.request').request.urlopen('http://127.0.0.1:8765/source.txt', timeout=2).read().decode()"
    until(lambda: ask(pair, fetch) == "project", "the app to serve")
    assert ask_box(pair, f"os.path.exists({str(wt / 'source.txt')!r})") is False
    assert ask_box(pair, "os.listdir('.')") == []  # its working folder is an empty one of moshpit's own
    assert ask(pair, "open('new', 'w').name") == "error OSError"  # and read-only


@pytest.mark.parametrize("project", ["repo", "wt"])
def test_the_browser_box_shows_nothing_of_the_project_that_the_path_names(start, wt, tmp_path, monkeypatch, project):
    folder = wt if project == "wt" else tmp_path / "repo"
    (folder / "bin").mkdir(parents=True)
    (folder / "bin" / "tool").write_text("#!/bin/sh\n")
    monkeypatch.setenv("PATH", f"{folder / 'bin'}:{os.environ['PATH']}")
    pair = start(repo=tmp_path / "repo" if project == "repo" else None)
    assert ask_box(pair, f"os.path.exists({str(folder / 'bin' / 'tool')!r})") is False


def test_the_app_box_has_no_browser_folder_and_the_browser_box_has_it(start, wt, tmp_path, monkeypatch):
    home = tmp_path / "home"
    marker = home / ".cache" / "ms-playwright" / "marker"
    marker.parent.mkdir(parents=True)
    marker.write_text("chrome")
    monkeypatch.setenv("HOME", str(home))
    pair = start(["sh", "-c", f"test -e {marker}; echo $? > part; mv part seen; exec sleep 600"])
    until((wt / "seen").exists, "the app to look")
    assert (wt / "seen").read_text().strip() == "1"
    assert ask_box(pair, f"os.path.exists({str(marker)!r})") is True


def test_the_app_box_sees_no_process_and_no_descriptor_of_the_other_box(start, wt):
    look = """
import json, os
seen = [open(f"/proc/{p}/cmdline", "rb").read().decode(errors="replace") for p in os.listdir("/proc") if p.isdigit()]
fds = {}
for fd in os.listdir("/proc/self/fd"):
    try:
        fds[fd] = os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        pass
open("part", "w").write(json.dumps({"seen": seen, "fds": fds}))
os.rename("part", "seen.json")
import time; time.sleep(600)
"""
    pair = start(["python3", "-c", look])
    ask(pair, "1")  # the browser box runs
    until((wt / "seen.json").exists, "the app to look")
    seen = json.loads((wt / "seen.json").read_text())
    assert not [line for line in seen["seen"] if "eval(json.loads" in line]
    assert set(seen["fds"]) == {"0", "1", "2"} and seen["fds"]["0"] == "/dev/null", seen["fds"]
    assert seen["fds"]["1"] == seen["fds"]["2"]  # both are the log: the app has no way to the replies


def test_what_the_app_prints_stays_in_a_short_log_and_is_no_reply(start):
    pair = start(["sh", "-c", "head -c 1000000 /dev/zero | tr '\\0' x; echo; echo '\"forged\"'; exec sleep 600"])
    until(lambda: b"forged" in pair.log, "the app to print")
    assert len(pair.log) <= sandbox.PAIR_LOG_BYTES
    assert ask(pair, "1 + 1") == 2


# The port of the host over IPv4 and IPv6, and an abstract unix socket of the host. True: out of reach.
REACH = """
import socket
out = []
for family, to in ((socket.AF_INET, ("127.0.0.1", {v4})), (socket.AF_INET6, ("::1", {v6})), (socket.AF_UNIX, {name!r}),
                   (socket.AF_INET, ("192.0.2.1", 80))):
    with socket.socket(family) as s:
        s.settimeout(2)
        out.append(s.connect_ex(to) != 0)
"""


def test_both_boxes_are_off_the_host_network(start, wt):
    name = f"\0moshpit-test-{os.getpid()}"
    with socket.create_server(("127.0.0.1", 0)) as v4, socket.create_server(("::1", 0), family=socket.AF_INET6) as v6, \
            socket.socket(socket.AF_UNIX) as unix:
        unix.bind(name)
        unix.listen()
        reach = REACH.format(v4=v4.getsockname()[1], v6=v6.getsockname()[1], name=name)
        app = reach + "import json, os, time\nopen('part', 'w').write(json.dumps(out)); os.rename('part', 'seen'); time.sleep(600)"
        pair = start(["python3", "-c", app])
        assert ask(pair, f"(lambda d: (exec({reach!r}, d), d['out'])[1])({{}})") == [True] * 4
        until((wt / "seen").exists, "the app to look")
        assert json.loads((wt / "seen").read_text()) == [True] * 4


# hidden paths ----------------------------------------------------------------------------------------

def test_a_hidden_file_in_the_working_folder_cannot_be_read_and_the_rest_can(start, wt):
    (wt / "secret").write_text("s")
    start(["sh", "-c", "echo $(cat secret || echo closed) $(cat source.txt) > part; mv part seen; exec sleep 600"],
          app_hide=[wt / "secret"])
    until((wt / "seen").exists, "the app to look")
    assert (wt / "seen").read_text().split() == ["closed", "project"]


def test_a_hidden_file_below_a_folder_of_etc_cannot_be_read_in_either_box(start, wt):
    secret = next(p for p in sorted(Path("/etc").glob("*/*"))
                  if not p.is_symlink() and not p.parent.is_symlink() and p.is_file() and os.access(p, os.R_OK)
                  and p.stat().st_size)
    pair = start(["sh", "-c", 'cat "$0" > /dev/null; echo $? > part; mv part seen; exec sleep 600', str(secret)],
                 app_hide=[secret], browser_hide=[secret])
    until((wt / "seen").exists, "the app to look")
    assert (wt / "seen").read_text().strip() == "1"
    assert ask(pair, f"len(open({str(secret)!r}, 'rb').read())") == "error PermissionError"


WRITE = "(echo x > {0} && echo wrote || echo no) 2>/dev/null"


def written(pair, start_file: Path) -> str:
    until(lambda: start_file.exists() and start_file.read_text(), "the app to say what it could write")
    return start_file.read_text().strip()


@pytest.mark.parametrize("there", [True, False])
def test_the_app_cannot_write_in_the_claude_folder(start, wt, there):
    """The builder's own tools refuse to write there; the app is the builder's code and must not do it for them."""
    if there:
        (wt / ".claude").mkdir()
        (wt / ".claude" / "settings.json").write_text("{}")
    pair = start(["sh", "-c", WRITE.format(".claude/settings.json") + " > said; exec sleep 600"])
    assert written(pair, wt / "said") == "no"
    assert (wt / ".claude").is_dir()
    assert not there or (wt / ".claude" / "settings.json").read_text() == "{}"


@pytest.mark.parametrize("planted", ["link", "file"])
def test_a_claude_folder_that_is_not_a_folder_starts_nothing(wt, tmp_path, planted):
    if planted == "link":
        (tmp_path / "elsewhere").mkdir()
        (wt / ".claude").symlink_to(tmp_path / "elsewhere")
    else:
        (wt / ".claude").write_text("x")
    with pytest.raises(sandbox.BesideError):
        sandbox.start_beside(SLEEPS, SLEEPS, cwd=wt, kind="mobile")


def test_a_close_from_another_thread_leaves_the_pipes_until_the_read_is_done(start, monkeypatch):
    """Idle time, stop and the end of a run close a session while its call waits for a reply. A pipe closed under
    the read would let its number be used again while the read still holds it."""
    pair = start(browser=SLEEPS)
    reading, go, said = threading.Event(), threading.Event(), []
    real = pair._ready

    def ready(*args):
        reading.set()
        go.wait(30)
        return real(*args)

    monkeypatch.setattr(pair, "_ready", ready)

    def read():
        try:
            pair.read_line(100, timeout=20)
        except sandbox.BesideError as e:
            said.append(e.reason)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    assert reading.wait(30)
    closer = threading.Thread(target=pair.close, daemon=True)
    closer.start()
    until(lambda: pair._proc.poll() is not None, "close to have killed the boxes")
    closer.join(1)
    assert closer.is_alive() and not pair._proc.stdout.closed
    go.set()
    until(lambda: not reader.is_alive() and not closer.is_alive(), "both to come back")
    assert said == ["the sandboxes have ended"] and pair.ended


def test_a_read_after_the_pipes_are_closed_says_the_pair_has_ended(start, monkeypatch):
    """Also while close still has things to tidy away."""
    pair = start()
    said = []

    def rmdir(path):
        try:
            pair.read_line(100, timeout=1)
        except sandbox.BesideError as e:
            said.append(e.reason)

    with monkeypatch.context() as patched:  # the test's own folders are removed with the real one
        patched.setattr(sandbox.os, "rmdir", rmdir)
        assert pair.close() is True
    assert said == ["the sandboxes have ended"]


@pytest.mark.parametrize("box", ["app", "browser"])
def test_a_named_tree_that_holds_a_hidden_path_is_refused(wt, tmp_path, box):
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "secret").write_text("s")
    (tree / "other").write_text("o")
    with nothing_new_left_open(), pytest.raises(sandbox.BesideError) as e:
        sandbox.start_beside(SLEEPS, ANSWERS, cwd=wt, kind="mobile",
                             **{f"{box}_ro": [tree], f"{box}_hide": [tree / "secret"]})
    assert e.value.reason == sandbox.BIND_REFUSED


@pytest.mark.parametrize("box", ["app", "browser"])
@pytest.mark.parametrize("hidden", ["its parent", "itself", "moshpit's source"])
def test_a_named_tree_inside_a_hidden_path_is_refused(wt, tmp_path, box, hidden):
    tree = tmp_path / "private" / "tree"
    tree.mkdir(parents=True)
    hide = {"its parent": tree.parent, "itself": tree}.get(hidden)
    if hidden == "moshpit's source":
        tree = hide = Path(sandbox.__file__).resolve().parents[2]
    with nothing_new_left_open(), pytest.raises(sandbox.BesideError) as e:
        sandbox.start_beside(SLEEPS, ANSWERS, cwd=wt, kind="mobile", **{f"{box}_ro": [tree], f"{box}_hide": [hide]})
    assert e.value.reason == sandbox.BIND_REFUSED


def test_a_working_folder_inside_a_hidden_path_is_refused(wt):
    with pytest.raises(sandbox.BesideError):
        sandbox.start_beside(SLEEPS, ANSWERS, cwd=wt, kind="mobile", app_hide=[wt.parent])


def test_a_path_folder_inside_a_hidden_path_is_left_out(start, wt, tmp_path, monkeypatch):
    tools = tmp_path / "private" / "bin"
    tools.mkdir(parents=True)
    (tools / "claude").write_text("#!/bin/sh\n")
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    pair = start(["sh", "-c", f"test -e {tools / 'claude'}; echo $? > part; mv part seen; exec sleep 600"],
                 app_hide=[tools.parent])
    until((wt / "seen").exists, "the app to look")
    assert (wt / "seen").read_text().strip() == "1"
    assert ask_box(pair, f"os.path.exists({str(tools / 'claude')!r})") is True


def test_without_a_sandbox_nothing_starts(wt, monkeypatch):
    monkeypatch.setattr(sandbox, "available", lambda: (False, "no sandbox here"))
    with nothing_new_left_open(), pytest.raises(sandbox.BesideError) as e:
        sandbox.start_beside(SLEEPS, ANSWERS, cwd=wt, kind="mobile")
    assert e.value.reason == "no sandbox here"


@pytest.mark.parametrize("script", ["#!/bin/sh\nexit 1\n", "#!/nonexistent\n"], ids=["says nothing", "cannot start"])
def test_a_launcher_that_does_not_start_leaves_nothing(wt, tmp_path, monkeypatch, script):
    assert sandbox.available() == (True, "")  # probed with the real one
    fake = tmp_path / "fake" / "bwrap"
    fake.parent.mkdir()
    fake.write_text(script)
    fake.chmod(0o755)
    monkeypatch.setattr(sandbox, "available", lambda: (True, ""))
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    with nothing_new_left_open(), pytest.raises(sandbox.BesideError, match="did not start"):
        sandbox.start_beside(SLEEPS, ANSWERS, cwd=wt, kind="mobile")
    assert not list(temp.glob("moshpit-browser-*"))


def test_a_neutral_folder_that_cannot_be_had_starts_nothing(wt, tmp_path, monkeypatch):
    assert sandbox.available() == (True, "")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "neutral").write_text("")  # a file where the folder should be
    monkeypatch.setattr(neutral, "_data_dir", tmp_path / "data")
    with nothing_new_left_open(), pytest.raises(sandbox.BesideError):
        sandbox.start_beside(SLEEPS, ANSWERS, cwd=wt, kind="mobile")


def test_an_unknown_kind_starts_nothing(wt):
    with pytest.raises(ValueError, match="unknown project command kind"):
        sandbox.start_beside(SLEEPS, ANSWERS, cwd=wt, kind="nothing")


# the end ---------------------------------------------------------------------------------------------

# A child of its own session that ignores SIGTERM and keeps writing, and an app that ignores it too.
STUBBORN = "trap '' TERM; setsid sh -c 'trap \"\" TERM; while :; do date > beat; sleep 0.05; done' & exec sleep 600"


def test_when_close_says_it_ended_nothing_of_the_pair_is_left(start, wt, tmp_path):
    marker = f"mark-{tmp_path.name}"
    pair = start(["sh", "-c", STUBBORN], [*ANSWERS, marker])
    ask(pair, "1")
    until((wt / "beat").exists, "the detached child to write")
    folder = ask_box(pair, "os.getcwd()")
    assert pair.close() is True
    assert _working_in(wt.resolve()) == [] and _running(marker) == []  # seen to end, not waited for here
    assert not Path(folder).exists()
    assert pair.close() is True
    for use in (lambda: pair.send(b"1\n", timeout=1), lambda: pair.read_line(10, timeout=1)):
        with pytest.raises(sandbox.BesideError, match="have ended"):
            use()


def test_close_waits_until_the_first_process_is_seen_to_have_ended(start, monkeypatch):
    """No test can make the kernel slow to end a process, so here the process never seems to end."""
    pair = start()
    with monkeypatch.context() as m:
        m.setattr(sandbox, "_started_at", lambda pid: pair._since)
        assert ends(lambda: pair.close(wait=0.3)) is False and not pair.ended
    assert pair.close() is True


def test_a_closed_pair_is_not_looked_at_again(start, monkeypatch):
    """Its numbers may belong to other processes by then."""
    pair = start()
    assert pair.close() is True
    monkeypatch.setattr(sandbox, "_started_at", lambda pid: pair._since)  # as if its first process's number lived again
    assert ends(lambda: pair.close(wait=0.3)) is True


def test_close_signals_no_group_of_a_launcher_that_was_reaped(start, monkeypatch):
    """Its number may belong to another process by then."""
    pair = start(browser=["true"])
    until(lambda: pair._proc.returncode is not None, "the launcher to be reaped")
    signalled = []
    monkeypatch.setattr(os, "killpg", lambda pid, sig: signalled.append(pid))
    assert pair.close() is True
    assert signalled == []


def test_a_reply_taken_back_by_the_box_does_not_hold_the_read_past_its_limit(start, monkeypatch):
    """The box can read its own reply away between "something is there" and the read. Stood in for here: "there"
    once, with nothing in the pipe, and a line only well after the limit."""
    pair = start(browser=["sh", "-c", "sleep 5; echo late; exec sleep 600"])
    real, answers = pair._ready, iter([True])
    monkeypatch.setattr(pair, "_ready", lambda *a: next(answers, None) or real(*a))
    with pytest.raises(sandbox.BesideError, match="no reply in time"):
        pair.read_line(100, timeout=1)


def test_close_does_not_say_ended_before_it_has_seen_the_end(start):
    pair = start()
    assert pair.close(wait=0) is False and not pair.ended  # no time to look again after the kill
    assert pair.close() is True


# moshpit, in a process of its own: it starts a pair and waits to be killed.
PARENT = """
import sys, time
from moshpit import sandbox
pair = sandbox.start_beside(["sh", "-c", sys.argv[2]], ["sleep", "600", sys.argv[3]], cwd=sys.argv[1], kind="mobile")
print("started", flush=True)
time.sleep(600)
"""


def test_nothing_is_left_after_a_kill_of_moshpit(wt, tmp_path):
    marker = f"600{os.getpid()}"
    parent = subprocess.Popen([sys.executable, "-c", PARENT, str(wt), STUBBORN, marker], stdout=subprocess.PIPE)
    try:
        assert parent.stdout is not None and parent.stdout.readline() == b"started\n"
        until((wt / "beat").exists, "the detached child to write")
    finally:
        parent.send_signal(signal.SIGKILL)
        parent.wait()
    until(lambda: not _working_in(wt.resolve()) and not _running(marker), "every process of the pair to end")


def test_a_pair_outlives_the_thread_that_started_it(start):
    made = []
    thread = threading.Thread(target=lambda: made.append(start()))
    thread.start()
    thread.join()
    until(lambda: not Path(f"/proc/self/task/{thread.native_id}").exists(), "the thread to be gone")
    assert ask(made[0], "1 + 1") == 2


@pytest.mark.parametrize("browser, limit, why", [
    (["sh", "-c", "exec yes | tr -d '\\n'"], 100_000, "too long"),
    (SLEEPS, 100, "no reply"),
    (["true"], 100, "ended"),
    (["sh", "-c", "echo aaaaaaaaaa; exec sleep 600"], 3, "too long"),
])
def test_a_bad_reply_closes_the_pair(start, wt, browser, limit, why):
    pair = start(["sh", "-c", STUBBORN], browser)
    with pytest.raises(sandbox.BesideError) as e:
        ends(lambda: pair.read_line(limit, timeout=2 if why == "no reply" else 20))
    assert why in e.value.reason
    assert pair.ended and _working_in(wt.resolve()) == []


def test_the_replies_are_lines_also_when_several_come_at_once(start):
    pair = start(browser=["sh", "-c", "printf 'one\\ntwo\\n'; exec sleep 600"])
    assert [pair.read_line(100, timeout=20), pair.read_line(100, timeout=20)] == [b"one", b"two"]


def test_a_box_that_does_not_read_closes_the_pair(start):
    pair = start(browser=SLEEPS)
    with pytest.raises(sandbox.BesideError):
        ends(lambda: pair.send(b"x" * 4_000_000, timeout=2))
    assert pair.ended


def test_a_write_to_a_box_that_has_ended_says_so(start):
    pair = start(browser=["true"])
    with pytest.raises(sandbox.BesideError, match="have ended"):
        ends(lambda: [pair.send(b"x" * 65536, timeout=20) for _ in range(1000)])
    assert pair.ended


# the launcher ----------------------------------------------------------------------------------------

def test_a_plain_child_of_the_launcher_does_not_outlive_it(wt, tmp_path):
    marker = f"601{os.getpid()}"
    launch = f"import subprocess; subprocess.Popen(['sleep', {marker!r}], start_new_session=True)"
    r = sandbox.run_beside(["true"], ["true"], lambda job: [sys.executable, "-I", "-c", launch], kind="mobile",
                           cwd=wt, timeout=30)
    assert r.returncode == 0, r
    until(lambda: not _running(marker), "the launcher's child to end")
