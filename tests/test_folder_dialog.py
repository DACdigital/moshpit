"""POST /v1/fs/choose-folder: the OS folder dialog opened on the moshpit computer. Every process is faked.

No test here may open a real dialog: an autouse guard makes the real Popen and killpg raise unless a fake world is in.
The route and the guard of the operator's routes are in moshpit.fs_routes.
"""

import itertools
import queue
import signal
import threading
from types import SimpleNamespace
from urllib.parse import quote

import pytest
import yaml
from fastapi.testclient import TestClient

import moshpit.api as moshpit_api
from moshpit import folder_dialog
from moshpit.api import create_app

REAL_STOP = folder_dialog._stop  # for the one test of _stop itself, before the guard replaces it

HANDLE = "/org/freedesktop/portal/desktop/request/1_42/tok"
LOCAL = "http://localhost:8765"  # the address the server is reached on; a non-loopback Host is refused
OWN = {"Origin": LOCAL}  # the UI's own request: same origin as the server
_pids = itertools.count(40000)


class Out:
    """A process stdout fed from a queue: readline blocks like a pipe, '' means closed."""

    def __init__(self):
        self.q = queue.Queue()

    def readline(self, limit=-1):
        return self.q.get()

    def close(self):
        self.q.put("")


class Pipe:
    """A process stdout read with read(n): a hanging process blocks until it is killed (bounded, never forever)."""

    def __init__(self, text="", hang=False):
        self.text, self.hang, self.ev = text, hang, threading.Event()

    def read(self, n=-1):
        if self.hang:
            self.ev.wait(10)
        out, self.text = (self.text, "") if n is None or n < 0 else (self.text[:n], self.text[n:])  # like a pipe: read once
        return out

    def close(self):
        self.ev.set()


class Proc:
    def __init__(self, argv, out="", rc=0, hang=False, stdout=None, err=""):
        self.argv, self.returncode = argv, rc
        self.killed = False
        self.stdout = stdout if stdout is not None else Pipe(out, hang)
        self.stderr = Pipe(err)
        self.pid = next(_pids)

    def kill(self):
        self.killed = True
        self.stdout.close()

    terminate = kill

    def wait(self, timeout=None):
        return self.returncode

    def poll(self):
        return self.returncode if self.killed else None


class World:
    """What is on the machine: `tools` on PATH, `portal` = ok | cancel | code2 | hang | broken | dead | apostrophe |
    mute | callhang."""

    def __init__(self, tools=("gdbus", "zenity", "kdialog"), portal="ok", zenity="ok", kdialog="ok", path=None,
                 zenity_out=None, exec_fail=()):
        self.tools, self.portal, self.zenity, self.kdialog, self.path = set(tools), portal, zenity, kdialog, path
        self.zenity_out, self.exec_fail = zenity_out, set(exec_fail)
        self.procs: list[Proc] = []
        self.started = threading.Event()  # set when the first fake process exists: the dialog is open
        self.stopped: list[Proc] = []  # what the module's own _stop was asked to kill
        self.monitor: Out | None = None
        self.close_oserror = False  # the portal Request.Close spawn fails (EMFILE and the like)
        self.zenity_stderr = ""

    def which(self, name):
        return f"/usr/bin/{name}" if name in self.tools else None

    def reply(self, how):
        if how == "ok":
            return (self.zenity_out if self.zenity_out is not None else self.path + "\n"), 0
        if how == "cancel":
            return "", 1
        return "boom", 2

    def uri(self):
        if self.portal == "apostrophe":
            return f'"file://{quote(self.path, safe="/\'")}"'
        return f"'file://{quote(self.path)}'"

    def popen(self, argv):  # the module's own _popen seam
        name = argv[0].rsplit("/", 1)[-1]
        if name in self.exec_fail:
            raise FileNotFoundError(name)
        if name == "gdbus" and self.close_oserror and any("Request.Close" in a for a in argv):
            raise OSError(24, "Too many open files")
        if name == "gdbus" and "monitor" in argv:
            self.monitor = Out()
            if self.portal == "dead":  # no such service: the monitor exits at once
                self.monitor.close()
            elif self.portal == "mute":  # the service is there but never emits a line
                pass
            else:
                self.monitor.q.put("Monitoring signals from all objects owned by org.freedesktop.portal.Desktop\n")
            p = Proc(argv, stdout=self.monitor)
        elif name == "gdbus" and any("OpenFile" in a for a in argv):
            if self.portal == "broken":
                p = Proc(argv, out="", rc=1)
            elif self.portal == "callhang":  # the call itself never answers: _run kills it at its timeout
                p = Proc(argv, out="", hang=True)
            else:
                if self.portal in ("ok", "apostrophe"):
                    self.monitor.q.put(f"{HANDLE}: org.freedesktop.portal.Request.Response "
                                       f"(uint32 0, {{'uris': <[{self.uri()}]>}})\n")
                elif self.portal == "cancel":
                    self.monitor.q.put(f"{HANDLE}: org.freedesktop.portal.Request.Response (uint32 1, {{}})\n")
                elif self.portal == "code2":
                    self.monitor.q.put(f"{HANDLE}: org.freedesktop.portal.Request.Response (uint32 2, {{}})\n")
                p = Proc(argv, out=f"(objectpath '{HANDLE}',)\n")
        elif name == "gdbus":  # Request.Close
            p = Proc(argv)
        elif name == "zenity":
            out, rc = self.reply(self.zenity if self.zenity != "hang" else "ok")
            p = Proc(argv, out=out, rc=rc, hang=self.zenity == "hang", err=self.zenity_stderr)
        elif name == "kdialog":
            out, rc = self.reply(self.kdialog)
            p = Proc(argv, out=out, rc=rc)
        else:
            raise AssertionError(f"unexpected process {argv}")
        self.procs.append(p)
        self.started.set()
        return p

    def stop(self, p):  # the module's own _stop seam: the whole group is killed there
        self.stopped.append(p)
        p.kill()

    def names(self):
        return [p.argv[0].rsplit("/", 1)[-1] for p in self.procs]


def _no_real_processes(*a, **kw):
    raise AssertionError("a test tried to start or kill a real process")


@pytest.fixture(autouse=True)
def guard(monkeypatch):
    # The module's own seams, never the global subprocess.Popen: a merge that makes create_app probe the sandbox
    # (a subprocess.run) must not be caught by a fake meant for the dialog.
    monkeypatch.setattr(folder_dialog, "_popen", _no_real_processes)
    monkeypatch.setattr(folder_dialog, "_stop", _no_real_processes)
    # create_app asks the sandbox probe at start; the app's own seam keeps these tests off a real bwrap
    monkeypatch.setattr(moshpit_api, "sandbox_status", lambda: {"ok": True, "message": ""})
    for k in ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS"):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def dialog_timeout():
    """fs.dialog_timeout_s in the test config. Long, so a slow machine never closes a dialog the test expects to be
    open; a test that expects the timeout sets 0.4 with @pytest.mark.parametrize("dialog_timeout", [0.4])."""
    return 30


@pytest.fixture
def home(tmp_path, monkeypatch, dialog_timeout):
    h = tmp_path / "home"
    (h / "work" / "proj").mkdir(parents=True)
    (h / ".ssh").mkdir()
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent/bus")
    monkeypatch.setenv("SECRET_TOKEN", "do-not-pass")
    cfg = tmp_path / "cfg" / "cfg.yaml"  # its own folder: the config folder is denied with everything below it
    cfg.parent.mkdir()
    cfg.write_text(yaml.safe_dump({"fs": {"roots": [str(h)], "dialog_timeout_s": dialog_timeout}}))
    monkeypatch.setenv("MOSHPIT_CONFIG", str(cfg))
    return h


@pytest.fixture
def api(tmp_path, home):
    app = create_app(tmp_path / "db" / "api.db")
    with TestClient(app, base_url=LOCAL) as c:
        yield c


def use(monkeypatch, world):
    monkeypatch.setattr(folder_dialog, "_popen", world.popen)
    monkeypatch.setattr(folder_dialog, "_stop", world.stop)
    monkeypatch.setattr(folder_dialog, "_which", world.which)
    return world


def choose(api, headers=OWN):
    return api.post("/v1/fs/choose-folder", headers=headers)


def slot_is_free():
    ok = folder_dialog._slot.acquire(blocking=False)
    if ok:
        folder_dialog._slot.release()
    return ok


def test_portal_returns_a_checked_path(api, home, monkeypatch):
    w = use(monkeypatch, World(path=str(home / "work" / "proj")))
    r = choose(api)
    assert r.status_code == 200, r.text
    assert r.json() == {"cancelled": False, "path": str(home / "work" / "proj")}
    assert "zenity" not in w.names()


def test_portal_cancel(api, home, monkeypatch):
    use(monkeypatch, World(portal="cancel", path=str(home)))
    assert choose(api).json() == {"cancelled": True, "path": None}


def test_portal_uri_with_an_apostrophe_is_double_quoted_and_decoded(api, home, monkeypatch):
    d = home / "work" / "Alex's proj ł"
    d.mkdir()
    w = use(monkeypatch, World(portal="apostrophe", path=str(d)))
    r = choose(api)
    assert r.status_code == 200, r.text
    assert r.json() == {"cancelled": False, "path": str(d)}
    assert w.names().count("zenity") == 0  # one dialog only


def test_portal_uri_percent_escapes_are_decoded(api, home, monkeypatch):
    d = home / "work" / "a b%c"
    d.mkdir()
    use(monkeypatch, World(path=str(d)))
    assert choose(api).json() == {"cancelled": False, "path": str(d)}


def test_portal_response_code_2_is_an_error_and_never_opens_a_second_dialog(api, home, monkeypatch):
    w = use(monkeypatch, World(portal="code2", path=str(home)))
    r = choose(api)
    assert r.json() == {"cancelled": True, "path": None}  # the field stays as it was
    assert "zenity" not in w.names() and "kdialog" not in w.names()
    assert slot_is_free()


def test_portal_cancel_never_opens_a_second_dialog(api, home, monkeypatch):
    w = use(monkeypatch, World(portal="cancel", path=str(home)))
    choose(api)
    assert "zenity" not in w.names() and "kdialog" not in w.names()


def test_portal_unreachable_falls_back_to_zenity(api, home, monkeypatch):
    w = use(monkeypatch, World(portal="dead", path=str(home / "work")))
    assert choose(api).json() == {"cancelled": False, "path": str(home / "work")}
    assert w.names()[-1] == "zenity"


def test_gdbus_that_cannot_start_falls_back_to_zenity(api, home, monkeypatch):
    w = use(monkeypatch, World(exec_fail=("gdbus",), path=str(home / "work")))
    assert choose(api).json() == {"cancelled": False, "path": str(home / "work")}
    assert w.names() == ["zenity"]
    assert slot_is_free()


@pytest.mark.parametrize("dialog_timeout", [0.4])
def test_portal_timeout_closes_the_dialog(api, home, monkeypatch):
    w = use(monkeypatch, World(portal="hang", path=str(home)))
    r = choose(api)
    assert r.status_code == 504 and r.json()["error"]["code"] == "FOLDER_DIALOG_TIMEOUT"
    assert w.procs[0].killed  # the monitor
    assert any(a.endswith("Request.Close") or "Close" in a for a in w.procs[-1].argv)  # the dialog itself
    assert slot_is_free()


def test_no_portal_falls_back_to_zenity(api, home, monkeypatch):
    w = use(monkeypatch, World(tools=("zenity",), path=str(home / "work")))
    assert choose(api).json() == {"cancelled": False, "path": str(home / "work")}
    assert w.names() == ["zenity"]
    assert w.procs[0].argv[1:3] == ["--file-selection", "--directory"]


def test_broken_portal_falls_back_to_zenity_then_kdialog(api, home, monkeypatch):
    w = use(monkeypatch, World(portal="broken", zenity="broken", path=str(home / "work")))
    assert choose(api).json() == {"cancelled": False, "path": str(home / "work")}
    assert w.names()[-2:] == ["zenity", "kdialog"]
    assert "--getexistingdirectory" in w.procs[-1].argv


def test_zenity_cancel_does_not_try_kdialog(api, home, monkeypatch):
    w = use(monkeypatch, World(tools=("zenity", "kdialog"), zenity="cancel", path=str(home)))
    assert choose(api).json() == {"cancelled": True, "path": None}
    assert "kdialog" not in w.names()


@pytest.mark.parametrize("dialog_timeout", [0.4])
def test_zenity_timeout_kills_the_process_group(api, home, monkeypatch):
    w = use(monkeypatch, World(tools=("zenity",), zenity="hang", path=str(home)))
    r = choose(api)
    assert r.status_code == 504 and r.json()["error"]["code"] == "FOLDER_DIALOG_TIMEOUT"
    assert w.procs[0].killed
    assert w.procs[0] in w.stopped  # killed through _stop, which kills the whole group (tested below)
    assert slot_is_free()  # the slot is free again after a timeout


@pytest.mark.parametrize("dialog_timeout", [0.4])
def test_timeout_is_never_a_408(api, home, monkeypatch):
    use(monkeypatch, World(tools=("zenity",), zenity="hang", path=str(home)))
    assert choose(api).status_code != 408


def test_nothing_on_the_machine_is_no_desktop(api, home, monkeypatch):
    use(monkeypatch, World(tools=(), path=str(home)))
    r = choose(api)
    assert r.status_code == 409 and r.json()["error"]["code"] == "NO_DESKTOP"
    assert slot_is_free()


def test_no_display_is_no_desktop_and_starts_nothing(api, home, monkeypatch):
    monkeypatch.delenv("DISPLAY")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    w = use(monkeypatch, World(path=str(home)))
    r = choose(api)
    assert r.status_code == 409 and r.json()["error"]["code"] == "NO_DESKTOP"
    assert w.procs == []


def test_second_request_is_busy(api, home, monkeypatch):
    # The first dialog stays open until this test kills it. The fixture timeout (30 s) is above the fake hang pipe's own
    # 10 s cap (Pipe.read), so the only other end of the first dialog is that cap, far longer than this test runs.
    w = use(monkeypatch, World(tools=("zenity",), zenity="hang", path=str(home)))
    first = {}
    t = threading.Thread(target=lambda: first.update(r=choose(api)))
    t.start()
    assert w.started.wait(5), "the first dialog never started"
    r = choose(api)
    assert r.status_code == 409 and r.json()["error"]["code"] == "FOLDER_DIALOG_BUSY", (r.status_code, r.text)
    assert not slot_is_free()  # busy until the first one ends
    w.procs[0].kill()  # the first dialog goes away
    t.join(5)
    assert not t.is_alive()
    assert len(w.procs) == 1
    assert slot_is_free()
    # and the slot is free again
    use(monkeypatch, World(tools=("zenity",), path=str(home / "work")))
    assert choose(api).status_code == 200


@pytest.mark.parametrize("dialog_timeout", [0.4])
def test_slot_is_free_after_a_timeout_and_the_next_request_works(api, home, monkeypatch):
    use(monkeypatch, World(tools=("zenity",), zenity="hang", path=str(home)))
    assert choose(api).status_code == 504
    assert slot_is_free()
    use(monkeypatch, World(tools=("zenity",), path=str(home / "work")))
    assert choose(api).json() == {"cancelled": False, "path": str(home / "work")}


def test_dialog_processes_get_a_fixed_argv_no_shell_and_a_small_env(api, home, monkeypatch):
    w = use(monkeypatch, World(tools=("zenity",), path=str(home)))
    choose(api)
    assert isinstance(w.procs[0].argv, list)
    kw = folder_dialog._popen_kwargs()  # what the real _popen passes to subprocess.Popen
    assert kw["shell"] is False
    assert kw["start_new_session"] is True
    env = kw["env"]
    assert "SECRET_TOKEN" not in env and env["DISPLAY"] == ":99"
    assert set(env) <= set(folder_dialog.ENV_KEYS)


def test_xauthority_is_passed_on(home, monkeypatch):
    monkeypatch.setenv("XAUTHORITY", "/run/user/1000/xauth_x")
    assert folder_dialog._env()["XAUTHORITY"] == "/run/user/1000/xauth_x"


def test_stop_kills_the_whole_process_group(monkeypatch):
    seen = []
    monkeypatch.setattr(folder_dialog.os, "killpg", lambda pid, sig: seen.append((pid, sig)))  # a fake, never a real kill
    p = Proc(["x"])
    REAL_STOP(p)
    assert seen == [(p.pid, signal.SIGKILL)]  # the group id is the pid (start_new_session), not only the process


def test_zenity_output_is_read_as_bytes_with_surrogateescape():
    assert folder_dialog._popen_kwargs()["errors"] == "surrogateescape"


def test_non_utf8_zenity_output_is_a_plain_refusal(api, home, monkeypatch):
    use(monkeypatch, World(tools=("zenity",), zenity_out=str(home / "work") + "/\udcff\n", path=str(home)))
    r = choose(api)
    assert r.status_code == 502 and r.json()["error"]["code"] == "FOLDER_DIALOG_BAD_OUTPUT"
    assert slot_is_free()


def test_zenity_output_with_more_than_one_line_is_refused(api, home, monkeypatch):
    out = f"{home / 'work'}\n{home / 'work' / 'proj'}\n"
    use(monkeypatch, World(tools=("zenity",), zenity_out=out, path=str(home)))
    r = choose(api)
    assert r.status_code == 502 and r.json()["error"]["code"] == "FOLDER_DIALOG_BAD_OUTPUT"


def test_zenity_output_is_capped_and_the_process_group_killed(api, home, monkeypatch):
    w = use(monkeypatch, World(tools=("zenity",), zenity_out="/" + "a" * (folder_dialog.MAX_OUTPUT + 10), path=str(home)))
    r = choose(api)
    assert r.status_code == 502 and r.json()["error"]["code"] == "FOLDER_DIALOG_BAD_OUTPUT"
    assert w.stopped


def test_a_path_with_a_newline_from_the_dialog_is_refused(api, home, monkeypatch):
    use(monkeypatch, World(portal="apostrophe", path=str(home / "work") + "/a\nb"))
    r = choose(api)
    assert r.status_code in (400, 502), r.text
    assert r.json()["error"]["code"] in ("PATH_INVALID", "FOLDER_DIALOG_BAD_OUTPUT")


# the request must come from moshpit's own UI: another web page can send a no-cors POST with no body


def test_a_foreign_origin_is_refused_and_no_dialog_opens(api, home, monkeypatch):
    w = use(monkeypatch, World(path=str(home / "work")))
    r = choose(api, {"Origin": "http://evil.example"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "FOREIGN_ORIGIN"
    assert w.procs == []
    assert slot_is_free()


@pytest.mark.parametrize("origin", ["null", "http://testserver:8765", "https://testserver", "http://127.0.0.1:5173", ""])
def test_other_origins_are_refused(api, home, monkeypatch, origin):
    w = use(monkeypatch, World(path=str(home / "work")))
    r = choose(api, {"Origin": origin})
    assert r.status_code == 403 and r.json()["error"]["code"] == "FOREIGN_ORIGIN"
    assert w.procs == []


def test_sec_fetch_site_cross_site_is_refused(api, home, monkeypatch):
    w = use(monkeypatch, World(path=str(home / "work")))
    for h in ({"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"},
              {**OWN, "Sec-Fetch-Site": "cross-site"}):
        r = choose(api, h)
        assert r.status_code == 403 and r.json()["error"]["code"] == "FOREIGN_ORIGIN", h
    assert w.procs == []


def test_no_origin_and_no_fetch_metadata_is_refused(api, home, monkeypatch):
    w = use(monkeypatch, World(path=str(home / "work")))
    r = choose(api, {})
    assert r.status_code == 403 and r.json()["error"]["code"] == "FOREIGN_ORIGIN"
    assert w.procs == []


@pytest.mark.parametrize("headers", [
    OWN,
    {**OWN, "Sec-Fetch-Site": "same-origin"},
    {"Sec-Fetch-Site": "same-origin"},
    {"Sec-Fetch-Site": "none"},
])
def test_the_uis_own_request_is_allowed(api, home, monkeypatch, headers):
    use(monkeypatch, World(path=str(home / "work")))
    r = choose(api, headers)
    assert r.status_code == 200, r.text
    assert r.json() == {"cancelled": False, "path": str(home / "work")}


def test_the_check_uses_the_host_the_server_was_reached_on(tmp_path, home, monkeypatch):
    use(monkeypatch, World(path=str(home / "work")))
    with TestClient(create_app(tmp_path / "db" / "o.db"), base_url="http://127.0.0.1:8765") as c:
        assert choose(c, {"Origin": "http://127.0.0.1:8765"}).status_code == 200
        assert choose(c, {"Origin": "http://localhost:8765"}).status_code == 403


def test_invalid_fs_roots_refuse_the_dialog_without_opening_it(tmp_path, home, monkeypatch):
    cfg = tmp_path / "cfg" / "bad.yaml"
    cfg.write_text("fs:\n  roots: []\n")
    monkeypatch.setenv("MOSHPIT_CONFIG", str(cfg))
    w = use(monkeypatch, World(path=str(home / "work")))
    with TestClient(create_app(tmp_path / "db" / "b.db"), base_url=LOCAL) as c:
        r = choose(c)
    assert r.status_code >= 400 and r.json()["error"]["code"] == "FS_ROOTS_INVALID"
    assert "fs.roots" in r.json()["error"]["message"]
    assert w.procs == []


@pytest.mark.parametrize("host", ["evil.example:8765", "evil.example", "127.0.0.1.evil.example:8765", "10.0.0.5:8765"])
def test_a_rebound_host_is_refused_even_with_a_matching_origin(tmp_path, home, monkeypatch, host):
    """DNS rebinding: the page's Host and Origin agree and Sec-Fetch-Site says same-origin, but the Host is not loopback."""
    w = use(monkeypatch, World(path=str(home / "work")))
    with TestClient(create_app(tmp_path / "db" / "r.db"), base_url=LOCAL) as c:
        r = choose(c, {"Host": host, "Origin": f"http://{host}", "Sec-Fetch-Site": "same-origin"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "FOREIGN_HOST", r.text
    assert w.procs == []
    assert slot_is_free()


@pytest.mark.parametrize("host", ["127.0.0.1:8765", "localhost:5173", "localhost", "[::1]:8765"])
def test_loopback_hosts_with_any_port_are_allowed(tmp_path, home, monkeypatch, host):
    use(monkeypatch, World(path=str(home / "work")))
    with TestClient(create_app(tmp_path / "db" / "l.db"), base_url=f"http://{host}") as c:
        r = choose(c, {"Origin": f"http://{host}", "Sec-Fetch-Site": "same-origin"})
    assert r.status_code == 200, r.text


class _BadUtf8Portal(World):
    def uri(self):
        return f"'file://{quote(self.path)}%FF'"


def test_a_portal_path_with_invalid_utf8_is_path_invalid(api, home, monkeypatch):
    use(monkeypatch, _BadUtf8Portal(path=str(home / "work")))
    r = choose(api)
    assert r.status_code == 400 and r.json()["error"]["code"] == "PATH_INVALID", r.text
    assert slot_is_free()


@pytest.mark.parametrize("make,want", [
    (lambda h, t: t / "outside", "PATH_OUTSIDE_ROOTS"),
    (lambda h, t: h / ".ssh", "PATH_DENIED"),
    (lambda h, t: h, "PATH_DENIED"),  # contains ~/.ssh
    (lambda h, t: h / "linkout", "PATH_OUTSIDE_ROOTS"),
    (lambda h, t: h / "work" / "file.txt", "PATH_NOT_A_DIRECTORY"),
])
def test_a_returned_path_gets_the_same_check_as_a_typed_one(api, home, tmp_path, monkeypatch, make, want):
    (tmp_path / "outside").mkdir()
    (home / "linkout").symlink_to(tmp_path / "outside")
    (home / "work" / "file.txt").write_text("x")
    use(monkeypatch, World(tools=("zenity",), path=str(make(home, tmp_path))))
    r = choose(api)
    assert r.status_code in (400, 403), r.text
    assert r.json()["error"]["code"] == want


# P4: the next tool is tried only when the one before it could not be reached at all


@pytest.mark.parametrize("dialog_timeout", [0.4])
def test_a_failed_close_after_a_portal_timeout_is_the_timeout_and_never_starts_zenity(api, home, monkeypatch):
    w = World(portal="hang", path=str(home))
    w.close_oserror = True
    use(monkeypatch, w)
    r = choose(api)
    assert r.status_code == 504 and r.json()["error"]["code"] == "FOLDER_DIALOG_TIMEOUT", r.text
    names = w.names()
    assert names == ["gdbus", "gdbus"], names  # monitor, call: the Close spawn raised and nothing else started
    assert "zenity" not in names and "kdialog" not in names
    assert slot_is_free()


def test_zenity_that_cannot_start_falls_back_to_kdialog(api, home, monkeypatch):
    w = use(monkeypatch, World(tools=("zenity", "kdialog"), exec_fail=("zenity",), path=str(home / "work")))
    assert choose(api).json() == {"cancelled": False, "path": str(home / "work")}
    assert w.names() == ["kdialog"]


# zenity: 1 = cancel, 5 = timeout, -1 (255) = error. GTK also exits 1 when it cannot open the display.


def test_zenity_that_cannot_open_the_display_is_an_error_not_a_silent_cancel(api, home, monkeypatch):
    w = World(tools=("zenity", "kdialog"), zenity="cancel", path=str(home))
    w.zenity_stderr = "Unable to init server: Could not connect\n(zenity:7): Gtk-WARNING **: cannot open display: :99\n"
    use(monkeypatch, w)
    r = choose(api)
    assert r.status_code == 502 and r.json()["error"]["code"] == "FOLDER_DIALOG_FAILED", r.text
    assert "kdialog" not in w.names()
    assert slot_is_free()


def test_zenity_cancel_with_unrelated_stderr_is_still_a_cancel(api, home, monkeypatch):
    w = World(tools=("zenity",), zenity="cancel", path=str(home))
    w.zenity_stderr = "Gtk-Message: failed to load module canberra-gtk-module\n"
    use(monkeypatch, w)
    assert choose(api).json() == {"cancelled": True, "path": None}


# P2: fs.dialog_timeout_s that is present but wrong is a stable 409, never a 500 or a silent 120 s


@pytest.mark.parametrize("value", [".inf", "-.inf", ".nan", "0", "-5", "0.0", "'fast'", "'30'", "true", "false", "null",
                                   "[1]", "{a: 1}", "601", "1e12", "9.3e9", "1e400"])
def test_a_bad_dialog_timeout_is_refused_with_a_stable_code_and_no_dialog(tmp_path, home, monkeypatch, value):
    cfg = tmp_path / "cfg" / "t.yaml"
    cfg.write_text(f"fs:\n  roots: ['{home}']\n  dialog_timeout_s: {value}\n")
    monkeypatch.setenv("MOSHPIT_CONFIG", str(cfg))
    w = use(monkeypatch, World(path=str(home / "work")))
    with TestClient(create_app(tmp_path / "db" / "t.db"), base_url=LOCAL) as c:
        r = choose(c)
    assert r.status_code == 409 and r.json()["error"]["code"] == "FS_DIALOG_TIMEOUT_INVALID", r.text
    assert "dialog_timeout_s" in r.json()["error"]["message"]
    assert w.procs == []
    assert slot_is_free()


@pytest.mark.parametrize("value", ["30", "120", "600", "600.0"])  # a dialog opens here: never a short deadline
def test_a_good_dialog_timeout_is_accepted(tmp_path, home, monkeypatch, value):
    cfg = tmp_path / "cfg" / "g.yaml"
    cfg.write_text(f"fs:\n  roots: ['{home}']\n  dialog_timeout_s: {value}\n")
    monkeypatch.setenv("MOSHPIT_CONFIG", str(cfg))
    use(monkeypatch, World(path=str(home / "work")))
    with TestClient(create_app(tmp_path / "db" / "g.db"), base_url=LOCAL) as c:
        assert choose(c).status_code == 200


@pytest.mark.parametrize("value", ["0.4", "1", "2.5", "30", "600"])  # no dialog opens: small and fractional values are fine
def test_the_configured_dialog_timeout_is_read_as_given(tmp_path, home, monkeypatch, value):
    from moshpit import userconfig

    cfg = tmp_path / "cfg" / "v.yaml"
    cfg.write_text(f"fs:\n  roots: ['{home}']\n  dialog_timeout_s: {value}\n")
    monkeypatch.setenv("MOSHPIT_CONFIG", str(cfg))
    assert userconfig.fs_dialog_timeout() == float(value)


def test_no_dialog_timeout_key_means_120_seconds(tmp_path, home, monkeypatch):
    from moshpit import userconfig

    cfg = tmp_path / "cfg" / "n.yaml"
    cfg.write_text(f"fs:\n  roots: ['{home}']\n")
    monkeypatch.setenv("MOSHPIT_CONFIG", str(cfg))
    assert userconfig.fs_dialog_timeout() == 120.0


# Exception chaining (B904): every raise inside an except block of folder_dialog says `from err` or `from None`,
# never an implicit chain. Each of the four is triggered here and pins which of the two it says. The module's own seams carry the tests (_popen/_stop through `use`, the clock as a fake):
# _Unavailable is caught inside choose_folder, so only a direct _portal call sees the object it was raised from.


class FakeClock:
    """The clock boundary: a fixed timestamp for the deadline maths, so no test reads the wall clock."""

    def monotonic(self) -> float:
        return 0.0


class ImpatientQueue(queue.Queue):
    """The same boundary for a bounded wait: a timed get gives up almost at once instead of after its real seconds."""

    def get(self, block=True, timeout=None):
        return super().get(block, None if timeout is None else 0.01)


def test_a_silent_monitor_leaves_the_portal_unavailable_with_a_clean_exception(monkeypatch):
    use(monkeypatch, World(portal="mute"))
    monkeypatch.setattr(folder_dialog, "queue", SimpleNamespace(Queue=ImpatientQueue, Empty=queue.Empty))
    # The fake never emits, so the monitor wait (5 s inside _portal, cut short here) ends in queue.Empty; the deadline
    # argument is not read on this path.
    with pytest.raises(folder_dialog._Unavailable) as caught:
        folder_dialog._portal("/usr/bin/gdbus", 0.0)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


def test_a_hanging_portal_call_leaves_the_portal_unavailable_with_a_clean_exception(monkeypatch):
    use(monkeypatch, World(portal="callhang"))
    # deadline 0.0 is in the past: the call gets the 0.01 s floor of _run and the hanging fake never answers in time.
    with pytest.raises(folder_dialog._Unavailable) as caught:
        folder_dialog._portal("/usr/bin/gdbus", 0.0)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


def test_a_portal_that_stops_answering_times_out_with_a_clean_exception(monkeypatch):
    use(monkeypatch, World(portal="hang"))
    monkeypatch.setattr(folder_dialog, "time", FakeClock())  # a fixed timestamp: the response wait gets its full 0.3 s
    with pytest.raises(TimeoutError) as caught:
        folder_dialog._portal("/usr/bin/gdbus", 0.3)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


def test_the_folder_dialog_timeout_error_keeps_its_cause(home, monkeypatch):
    use(monkeypatch, World(portal="hang", path=str(home)))
    with pytest.raises(folder_dialog.DialogError) as caught:
        folder_dialog.choose_folder(timeout=0.4)
    err = caught.value
    assert (err.status, err.code) == (504, "FOLDER_DIALOG_TIMEOUT")
    assert isinstance(err.__cause__, TimeoutError)
    assert slot_is_free()
