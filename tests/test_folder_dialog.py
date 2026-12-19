"""POST /v1/fs/choose-folder: the OS folder dialog opened on the moshpit computer. Every process is faked."""

import queue
import subprocess
import threading
import time

import pytest
import yaml
from fastapi.testclient import TestClient

from moshpit import folder_dialog
from moshpit.api import create_app

HANDLE = "/org/freedesktop/portal/desktop/request/1_42/tok"


class Out:
    """A process stdout fed from a queue: readline blocks like a pipe, '' means closed."""

    def __init__(self):
        self.q = queue.Queue()

    def readline(self):
        return self.q.get()

    def close(self):
        self.q.put("")


class Proc:
    def __init__(self, argv, out="", rc=0, hang=False, stdout=None):
        self.argv, self.out, self.returncode, self.hang = argv, out, rc, hang
        self.killed = False
        self.stdout = stdout
        self.pid = 999999

    def communicate(self, timeout=None):
        if self.hang:
            end = time.monotonic() + (timeout or 0)
            while not self.killed and time.monotonic() < end:
                time.sleep(0.01)
            if not self.killed:
                raise subprocess.TimeoutExpired(self.argv, timeout)
        return self.out, ""

    def kill(self):
        self.killed = True
        if self.stdout:
            self.stdout.close()

    terminate = kill

    def wait(self, timeout=None):
        return self.returncode

    def poll(self):
        return self.returncode if self.killed else None


class World:
    """What is on the machine: `tools` on PATH, `portal` = ok | cancel | hang | broken."""

    def __init__(self, tools=("gdbus", "zenity", "kdialog"), portal="ok", zenity="ok", kdialog="ok", path=None):
        self.tools, self.portal, self.zenity, self.kdialog, self.path = set(tools), portal, zenity, kdialog, path
        self.procs: list[Proc] = []
        self.envs: list[dict] = []
        self.kwargs: list[dict] = []
        self.monitor: Out | None = None

    def which(self, name):
        return f"/usr/bin/{name}" if name in self.tools else None

    def reply(self, how):
        if how == "ok":
            return self.path + "\n", 0
        if how == "cancel":
            return "", 1
        return "boom", 2

    def popen(self, argv, **kw):
        self.envs.append(kw.get("env"))
        self.kwargs.append(kw)
        name = argv[0].rsplit("/", 1)[-1]
        if name == "gdbus" and "monitor" in argv:
            self.monitor = Out()
            self.monitor.q.put("Monitoring signals from all objects owned by org.freedesktop.portal.Desktop\n")
            p = Proc(argv, stdout=self.monitor)
        elif name == "gdbus" and any("OpenFile" in a for a in argv):
            if self.portal == "broken":
                p = Proc(argv, out="", rc=1)
            else:
                if self.portal == "ok":
                    self.monitor.q.put(f"{HANDLE}: org.freedesktop.portal.Request.Response "
                                       f"(uint32 0, {{'uris': <['file://{self.path}']>}})\n")
                elif self.portal == "cancel":
                    self.monitor.q.put(f"{HANDLE}: org.freedesktop.portal.Request.Response (uint32 1, {{}})\n")
                p = Proc(argv, out=f"(objectpath '{HANDLE}',)\n")
        elif name == "gdbus":  # Request.Close
            p = Proc(argv)
        elif name == "zenity":
            out, rc = self.reply(self.zenity if self.zenity != "hang" else "ok")
            p = Proc(argv, out=out, rc=rc, hang=self.zenity == "hang")
        elif name == "kdialog":
            out, rc = self.reply(self.kdialog)
            p = Proc(argv, out=out, rc=rc)
        else:
            raise AssertionError(f"unexpected process {argv}")
        self.procs.append(p)
        return p

    def names(self):
        return [p.argv[0].rsplit("/", 1)[-1] for p in self.procs]


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    (h / "work" / "proj").mkdir(parents=True)
    (h / ".ssh").mkdir()
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent/bus")
    monkeypatch.setenv("SECRET_TOKEN", "do-not-pass")
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text(yaml.safe_dump({"fs": {"roots": [str(h)], "dialog_timeout_s": 0.4}}))
    monkeypatch.setenv("MOSHPIT_CONFIG", str(cfg))
    return h


@pytest.fixture
def api(tmp_path, home):
    app = create_app(tmp_path / "api.db")
    with TestClient(app) as c:
        yield c


def use(monkeypatch, world):
    monkeypatch.setattr(folder_dialog.subprocess, "Popen", world.popen)  # the real _popen still builds argv and env
    monkeypatch.setattr(folder_dialog, "_which", world.which)
    return world


def choose(api):
    return api.post("/v1/fs/choose-folder")


def test_portal_returns_a_checked_path(api, home, monkeypatch):
    w = use(monkeypatch, World(path=str(home / "work" / "proj")))
    r = choose(api)
    assert r.status_code == 200, r.text
    assert r.json() == {"cancelled": False, "path": str(home / "work" / "proj")}
    assert "zenity" not in w.names()


def test_portal_cancel(api, home, monkeypatch):
    use(monkeypatch, World(portal="cancel", path=str(home)))
    assert choose(api).json() == {"cancelled": True, "path": None}


def test_portal_timeout_closes_the_dialog(api, home, monkeypatch):
    w = use(monkeypatch, World(portal="hang", path=str(home)))
    r = choose(api)
    assert r.status_code == 408 and r.json()["error"]["code"] == "FOLDER_DIALOG_TIMEOUT"
    assert w.procs[0].killed  # the monitor
    assert any(a.endswith("Request.Close") or "Close" in a for a in w.procs[-1].argv)  # the dialog itself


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


def test_zenity_timeout_kills_the_process(api, home, monkeypatch):
    w = use(monkeypatch, World(tools=("zenity",), zenity="hang", path=str(home)))
    r = choose(api)
    assert r.status_code == 408 and r.json()["error"]["code"] == "FOLDER_DIALOG_TIMEOUT"
    assert w.procs[0].killed


def test_nothing_on_the_machine_is_no_desktop(api, home, monkeypatch):
    use(monkeypatch, World(tools=(), path=str(home)))
    r = choose(api)
    assert r.status_code == 409 and r.json()["error"]["code"] == "NO_DESKTOP"


def test_no_display_is_no_desktop_and_starts_nothing(api, home, monkeypatch):
    monkeypatch.delenv("DISPLAY")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    w = use(monkeypatch, World(path=str(home)))
    r = choose(api)
    assert r.status_code == 409 and r.json()["error"]["code"] == "NO_DESKTOP"
    assert w.procs == []


def test_second_request_is_busy(api, home, monkeypatch):
    w = use(monkeypatch, World(tools=("zenity",), zenity="hang", path=str(home)))
    first = {}
    t = threading.Thread(target=lambda: first.update(r=choose(api)))
    t.start()
    while not w.procs:
        pass
    r = choose(api)
    assert r.status_code == 409 and r.json()["error"]["code"] == "FOLDER_DIALOG_BUSY"
    w.procs[0].kill()  # the first dialog goes away
    t.join(5)
    assert len(w.procs) == 1
    # and the slot is free again
    use(monkeypatch, World(tools=("zenity",), path=str(home)))
    assert choose(api).status_code == 200


def test_dialog_processes_get_a_fixed_argv_no_shell_and_a_small_env(api, home, monkeypatch):
    w = use(monkeypatch, World(tools=("zenity",), path=str(home)))
    choose(api)
    kw = w.kwargs[0]
    assert not kw.get("shell")
    assert isinstance(w.procs[0].argv, list)
    assert "SECRET_TOKEN" not in w.envs[0] and w.envs[0]["DISPLAY"] == ":99"
    assert set(w.envs[0]) <= {"DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "HOME", "LANG"}


@pytest.mark.parametrize("make,want", [
    (lambda h, t: t / "outside", "PATH_OUTSIDE_ROOTS"),
    (lambda h, t: h / ".ssh", "PATH_DENIED"),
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
