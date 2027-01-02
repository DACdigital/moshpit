"""The builders' browser sessions (runs/browsers.py): one per run, with limits, ended with the run. A fake session
stands for the browser where only the rules are tested."""

import ast
import contextlib
import os
import threading
from pathlib import Path

import pytest

import moshpit
from moshpit import db
from moshpit.flow import browser
from moshpit.flow.render import find_chrome
from moshpit.runs import browsers
from tests import command_store
from tests.waiting import until

pytestmark = pytest.mark.usefixtures("real_home")
URL = "http://127.0.0.1:{port}/"
KEY = ("demo", "A-05.1")


class Fake:
    """What `Browser.start` gives. `ends` False: its end is not seen."""

    def __init__(self, started, command, url, **kw):
        self.command, self.url, self.kw = command, url, kw
        self.ends, self.closed, self.calls, self.fail = True, 0, [], None
        started.append(self)

    def close(self):
        self.closed += 1
        return self.ends

    def __getattr__(self, name):
        def act(*args):
            if self.fail:
                raise self.fail
            self.calls.append((name, *args))
            return f"did {name}"
        return act


class World:
    def __init__(self, tmp_path):
        self.repo = tmp_path / "repo"
        (self.repo / ".moshpit").mkdir(parents=True)
        (self.repo / ".moshpit" / "project.yaml").write_text(f"mobile_check:\n  url: '{URL}'\n")
        self.path = tmp_path / "world.db"
        db.init_db(self.path)
        conn = db.connect(self.path)
        conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('demo', 'u-demo', 'Demo', ?, '2026-01-01')", (str(self.repo),))
        conn.commit()
        conn.close()
        self.started: list[Fake] = []
        self.now = 1000.0
        self.pool = browsers.Browsers(self.db, start=lambda *a, **kw: Fake(self.started, *a, **kw),
                                      clock=lambda: self.now)
        self.task = browsers.Task("demo", str(self.repo), str(tmp_path / "wt"), ("/hidden",))

    @contextlib.contextmanager
    def db(self):
        conn = db.connect(self.path)
        try:
            yield conn
        finally:
            conn.close()

    def accept(self, line="npm run dev -- --port {port}"):
        with self.db() as conn:
            command_store.set_command(conn, "mobile_start", line)

    def call(self, action="read", *args, key=KEY):
        return self.pool.call(key, self.task, action, *args)


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.accept()
    yield w
    for fake in w.started:
        fake.ends = True
    w.pool.end_all()


def test_the_first_call_starts_the_accepted_command_and_later_calls_use_it(world):
    assert world.call("open", "/a") == "did open" and world.call("click", "#b") == "did click"
    [session] = world.started
    assert session.command == ["npm", "run", "dev", "--", "--port", "{port}"] and session.url == URL
    assert session.kw == {"cwd": world.task.folder, "app_hide": ("/hidden",), "repo": str(world.repo)}
    assert session.calls == [("open", "/a"), ("click", "#b")]


def test_each_run_has_its_own_session(world):
    world.call()
    world.call(key=("demo", "A-06.1"))
    assert len(world.started) == 2


@pytest.mark.parametrize("set_up, reason", [
    (lambda w: command_store.clear(w.conn, "mobile_start"), "no accepted start command"),
    (lambda w: command_store.offer_setting(w.conn, "mobile_start", "npm start {port}"), "not accepted yet"),
    (lambda w: (w.repo / ".moshpit" / "project.yaml").write_text("mobile_check: {}\n"), "no address"),
    (lambda w: (w.repo / ".moshpit" / "project.yaml").unlink(), "no address"),
])
def test_a_project_that_is_not_set_up_gives_a_reason_and_starts_nothing(world, set_up, reason):
    with world.db() as world.conn:
        command_store.clear(world.conn, "mobile_start")
        if reason == "no address":
            command_store.set_command(world.conn, "mobile_start", "npm start {port}")
        set_up(world)
    with pytest.raises(browsers.NoBrowser, match=reason):
        world.call()
    assert world.started == []


CHECKOUT = str(Path(moshpit.__file__).resolve().parents[2])


@pytest.mark.parametrize("repo, folder", [(CHECKOUT, None), (None, CHECKOUT)], ids=["project", "task-folder"])
def test_moshpits_own_checkout_has_no_browser_and_says_why(world, repo, folder):
    """The browser's box hides these two, and it needs moshpit's own code to run."""
    world.task = browsers.Task("demo", repo or str(world.repo), folder or world.task.folder, ())
    with pytest.raises(browsers.NoBrowser, match="its own checkout"):
        world.call()
    assert world.started == []


def test_a_run_that_may_not_read_moshpits_source_still_has_a_browser(world):
    """Every run of a moshpit that runs from a clone: the app's box hides it, the browser's box does not."""
    world.task = browsers.Task("demo", str(world.repo), world.task.folder, (CHECKOUT,))
    world.call()
    assert world.started[0].kw["app_hide"] == (CHECKOUT,)


def test_restart_ends_the_session_and_starts_a_new_one_with_the_command_of_now(world):
    world.call()
    world.accept("npm run other -- {port}")
    assert world.call("restart") is None
    first, second = world.started
    assert first.closed == 1 and second.command[2] == "other"


@pytest.mark.parametrize("action", ["close", "start", "_do", "__class__"])
def test_only_the_listed_actions_are_taken(world, action):
    with pytest.raises(browser.Refused):
        world.call(action)
    assert world.started == []


def test_a_broken_session_is_ended_and_the_next_call_starts_a_new_one(world):
    world.call()
    world.started[0].fail = browser.BrowserError("the browser gave a wrong reply")
    with pytest.raises(browsers.NoBrowser, match="wrong reply"):
        world.call()
    assert world.started[0].closed == 1
    assert world.call() == "did read" and len(world.started) == 2


def test_an_action_that_is_refused_keeps_the_session(world):
    world.call()
    world.started[0].fail = browser.Refused("no_match")
    with pytest.raises(browser.Refused):
        world.call()
    assert world.started[0].closed == 0


@pytest.mark.parametrize("wait, over", [(browsers.IDLE_S - 1, False), (browsers.IDLE_S, True)])
def test_a_session_left_idle_is_ended(world, wait, over):
    world.call()
    world.now += wait
    world.pool.expire()
    assert world.started[0].closed == over


def test_a_session_ends_after_its_total_time_however_busy(world):
    world.call()
    for _ in range(browsers.TOTAL_S // 300 - 1):
        world.now += 300
        world.call()
    world.pool.expire()
    assert world.started[0].closed == 0
    world.now += 300
    world.call()  # the old one is over: this call gets a new one
    assert world.started[0].closed == 1 and len(world.started) == 2


@pytest.mark.parametrize("action, args, limit", [
    ("read", (), browsers.MAX_ACTIONS), ("picture", ("phone",), browsers.MAX_PICTURES),
])
def test_a_run_has_a_number_of_actions_and_pictures(world, action, args, limit):
    for _ in range(limit):
        world.call(action, *args)
    with pytest.raises(browsers.NoBrowser, match=f"{limit}"):
        world.call(action, *args)
    world.call(action, *args, key=("demo", "A-06.1"))  # another run has its own


def test_at_most_three_sessions_and_a_fourth_is_told_to_try_later(world):
    keys = [("demo", f"A-0{n}.1") for n in range(5)]
    for key in keys[:browsers.MAX_SESSIONS]:
        world.call(key=key)
    with pytest.raises(browsers.NoBrowser, match="try again later"):
        world.call(key=keys[3])
    assert world.pool.end(keys[0]) is True
    world.call(key=keys[3])
    with pytest.raises(browsers.NoBrowser, match="try again later"):
        world.call(key=keys[4])


def test_a_start_that_fails_frees_its_place(world):
    fail = [True]

    def start(*a, **kw):
        if fail:
            raise browser.BrowserError("the app did not start")
        return Fake(world.started, *a, **kw)

    world.pool = browsers.Browsers(world.db, start=start, clock=lambda: world.now)
    for n in range(browsers.MAX_SESSIONS + 1):
        with pytest.raises(browsers.NoBrowser, match="did not start"):
            world.call(key=("demo", f"A-0{n}.1"))
    fail.clear()
    for n in range(browsers.MAX_SESSIONS):
        world.call(key=("demo", f"B-0{n}.1"))


def test_after_the_end_of_the_run_no_browser_starts(world):
    world.call()
    assert world.pool.end(KEY) is True and world.started[0].closed == 1
    with pytest.raises(browsers.NoBrowser, match="ended"):
        world.call()
    assert len(world.started) == 1


def test_a_run_that_is_closed_off_gets_no_browser(world):
    assert world.pool.close_off(KEY) is True
    with pytest.raises(browsers.NoBrowser, match="ended"):
        world.call()
    other = ("demo", "A-06.1")
    world.call(key=other)
    assert world.pool.close_off(other) is False and world.started[0].closed == 0  # `end` closes it
    with pytest.raises(browsers.NoBrowser, match="ended"):
        world.call(key=other)


def test_an_end_that_is_not_seen_is_said_and_holds_the_folder(world):
    world.call()
    world.started[0].ends = False
    assert world.pool.end(KEY) is False
    assert world.pool.held(world.task.folder) is True
    assert world.pool.held("/another") is False
    world.started[0].ends = True
    assert world.pool.held(world.task.folder) is False  # it looks again each time


def test_a_failed_start_whose_end_was_not_seen_is_kept_and_holds_the_folder(world):
    def start(*a, **kw):
        error = browser.BrowserError("the app did not start")
        error.still_running = Fake(world.started, *a, **kw)
        error.still_running.ends = False
        raise error

    world.pool = browsers.Browsers(world.db, start=start, clock=lambda: world.now)
    with pytest.raises(browsers.NoBrowser):
        world.call()
    with pytest.raises(browsers.NoBrowser, match="could not be ended"):
        world.call()  # never a second one beside it
    assert world.pool.end(KEY) is False and world.pool.held(world.task.folder) is True
    assert len(world.started) == 1
    world.started[0].ends = True


def test_sessions_that_were_not_seen_to_end_keep_their_places(world):
    keys = [("demo", f"A-0{n}.1") for n in range(browsers.MAX_SESSIONS)]
    for key in keys:
        world.call(key=key)
        world.started[-1].ends = False
        assert world.pool.end(key) is False
    with pytest.raises(browsers.NoBrowser, match="try again later"):
        world.call()


def test_a_live_run_whose_session_did_not_end_holds_its_folder(world):
    world.call()
    world.started[0].ends, world.started[0].fail = False, browser.BrowserError("the browser gave a wrong reply")
    with pytest.raises(browsers.NoBrowser, match="wrong reply"):
        world.call()
    assert world.pool.held(world.task.folder) is True
    assert world.started[0].closed == 1  # the run is not over: looking does not close it


def test_a_session_of_a_failed_start_is_watched(world):
    def start(*a, **kw):
        error = browser.BrowserError("the app did not start")
        error.still_running = Fake(world.started, *a, **kw)
        raise error

    world.pool = browsers.Browsers(world.db, start=start, clock=lambda: world.now, every=0.01)
    with pytest.raises(browsers.NoBrowser, match="did not start"):
        world.call()
    until(lambda: world.started[0].closed, "the watch to end it")


def test_a_call_whose_run_ended_while_its_session_started_is_not_done(world):
    def start(*a, **kw):
        world.pool.close_off(KEY)
        return Fake(world.started, *a, **kw)

    world.pool = browsers.Browsers(world.db, start=start, clock=lambda: world.now)
    with pytest.raises(browsers.NoBrowser, match="ended"):
        world.call("open", "/late")
    assert world.started[0].calls == []
    assert world.pool.end(KEY) is True and world.started[0].closed == 1


def test_the_end_waits_for_the_call_that_is_under_way(world):
    inside, go, result = threading.Event(), threading.Event(), []
    world.call()

    def slow(*args):
        inside.set()
        go.wait(30)
        return "done"

    world.started[0].read = slow
    caller = threading.Thread(target=lambda: result.append(world.call()), daemon=True)
    caller.start()
    assert inside.wait(30)
    ender = threading.Thread(target=lambda: result.append(world.pool.end(KEY)), daemon=True)
    ender.start()
    ender.join(0.5)
    assert ender.is_alive() and world.started[0].closed == 0
    world.pool.expire()  # does not end a session under its call, and does not wait for it
    assert world.started[0].closed == 0
    go.set()
    until(lambda: len(result) == 2, "the call and the end")
    assert result == ["done", True]


def test_a_call_that_waited_while_its_run_ended_is_not_done(world):
    inside, go, said = threading.Event(), threading.Event(), []
    world.call()

    def slow(*args):
        inside.set()
        go.wait(30)
        return "done"

    def call():
        try:
            said.append(world.call())
        except browsers.NoBrowser as e:
            said.append(e.reason)

    world.started[0].read = slow
    first = threading.Thread(target=call, daemon=True)
    first.start()
    assert inside.wait(30)
    second = threading.Thread(target=call, daemon=True)
    second.start()
    second.join(0.2)
    assert world.pool.close_off(KEY) is False
    go.set()
    until(lambda: len(said) == 2, "both calls")
    assert sorted(said) == ["done", "the run has ended"]


def test_the_end_of_a_run_that_had_no_browser_is_seen(world):
    assert world.pool.end(("demo", "A-09.1")) is True


def test_one_thread_watches_however_many_sessions(world):
    before = set(threading.enumerate())
    world.call()
    world.call(key=("demo", "A-06.1"))
    assert [t.name for t in set(threading.enumerate()) - before] == ["moshpit-browsers"]


def test_idle_sessions_are_ended_without_a_call(world):
    world.pool = browsers.Browsers(world.db, start=lambda *a, **kw: Fake(world.started, *a, **kw),
                                   clock=lambda: world.now, every=0.01)
    world.call()
    world.now += browsers.IDLE_S
    until(lambda: world.started[0].closed, "the watch to end it")


def test_only_this_module_starts_a_browser():
    """`Browser.start` takes a command as it is: in runs/browsers.py it is the accepted one. flow/pictures.py starts the
    one it is given and no other (tests/test_pictures.py), and its caller gives it the accepted one. No other caller."""
    src = Path(moshpit.__file__).parent
    users = {str(f.relative_to(src)) for f in src.rglob("*.py")
             for n in ast.walk(ast.parse(f.read_text()))
             if isinstance(n, ast.Attribute) and n.attr == "start" and ast.unparse(n.value).split(".")[-1] == "Browser"}
    assert users == {"runs/browsers.py", "flow/pictures.py"}


# with a real browser and the run's hidden paths --------------------------------------------------------

APP = r"""
import http.server, sys
class Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        seen = []
        for name in sys.argv[2:]:
            try:
                open(name, "rb").read(1)
                seen.append("READ " + name)
            except OSError:
                seen.append("closed")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(" ".join(seen).encode())
    def log_message(self, *args):
        pass
http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Page).serve_forever()
"""


@pytest.mark.skipif(not find_chrome(), reason="no browser")
def test_the_app_reads_none_of_what_the_run_must_not_read(world, tmp_path, monkeypatch):
    """The run's own list, from moshpit. Its files lie where the app's box would show them: in the task folder and in
    a folder of PATH. Without the list they are read, so the list is what closes them."""
    from moshpit.runs import manager

    wt, tools = Path(world.task.folder), tmp_path / "tools"
    (wt / "private").mkdir(parents=True)
    tools.mkdir()
    (wt / "app.py").write_text(APP)
    (wt / "own.txt").write_text("project")
    secrets = [wt / "private" / "key", tools / "token"]
    for f in secrets:
        f.write_text("FAKE")
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setenv("MOSHPIT_DENY_READ", ":".join(str(f) for f in secrets))
    with world.db() as conn:
        project = dict(conn.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
        hide = manager.deny_read(conn, project, tmp_path / "data")
    # The tests run moshpit from a clone, as the README installs it: it is on the list, unless the project lies inside
    # it, as in the scratch copy of tools/guard_mutation.py, which keeps the test folders in itself.
    assert (CHECKOUT in hide) is not Path(project["repo_path"]).resolve().is_relative_to(CHECKOUT)
    world.accept("python3 app.py {port} own.txt " + " ".join(str(f) for f in secrets))
    seen = []
    for n, hidden in enumerate((hide, ())):
        pool, key = browsers.Browsers(world.db), ("demo", f"A-0{n}.1")
        task = browsers.Task("demo", str(world.repo), str(wt), hidden)
        try:
            pool.call(key, task, "open", "/")
            seen.append(pool.call(key, task, "read")[1].split())
        finally:
            assert pool.end(key) is True
    assert seen[0] == ["READ", "own.txt", "closed", "closed"]
    assert seen[1] == ["READ", "own.txt", "READ", str(secrets[0]), "READ", str(secrets[1])]
