"""Open the OS folder dialog on the moshpit computer and return the path the person chose.

A browser cannot hand a server a folder path, so the server opens the dialog on its own desktop: the
xdg-desktop-portal FileChooser (through the `gdbus` CLI), then `zenity`, then `kdialog`. Nothing is installed.

This is the only module that starts the dialog processes. Every argv is fixed (no shell, no user text) and the
process gets a small environment. One dialog at a time; each has a timeout and is killed or closed at the end.
The path that comes back is NOT checked here: the caller runs it through `pathguard.check_dir`.
"""

import os
import queue
import re
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import unquote, urlparse

from moshpit import userconfig

ENV_KEYS = ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "HOME", "LANG")
TITLE = "Choose the project folder"
PORTAL = ["--session", "--dest", "org.freedesktop.portal.Desktop"]
_HANDLE = re.compile(r"^/org/freedesktop/portal/desktop/request/\w+/\w+$")
_RESPONSE = re.compile(r"^(\S+): org\.freedesktop\.portal\.Request\.Response \(uint32 (\d+), (.*)\)\s*$")
_URI = re.compile(r"'(file://[^']*)'")
_slot = threading.Lock()


class DialogError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class _Unavailable(Exception):
    """This way of opening a dialog does not work here: try the next one."""


def _env() -> dict[str, str]:
    return {k: os.environ[k] for k in ENV_KEYS if k in os.environ}


def _which(name: str) -> str | None:
    return shutil.which(name)


def _popen(argv: list[str]):
    return subprocess.Popen(argv, shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, env=_env(), start_new_session=True, text=True)


def _stop(p) -> None:
    try:
        p.kill()
        p.wait(timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _run(argv: list[str], timeout: float) -> tuple[int, str]:
    """Run to the end, or kill at the timeout (the caller sees TimeoutError)."""
    p = _popen(argv)
    try:
        out, _ = p.communicate(timeout=max(timeout, 0.01))
    except subprocess.TimeoutExpired:
        _stop(p)
        raise TimeoutError
    return p.returncode, out or ""


def _portal(gdbus: str, deadline: float) -> str | None:
    """The portal FileChooser. The Response signal is read with `gdbus monitor`, started before the call."""
    lines: queue.Queue = queue.Queue()
    mon = _popen([gdbus, "monitor", *PORTAL])

    def pump():
        for line in iter(mon.stdout.readline, ""):
            lines.put(line)
        lines.put(None)

    threading.Thread(target=pump, daemon=True).start()
    handle = None
    try:
        try:
            if lines.get(timeout=5) is None:
                raise _Unavailable
        except queue.Empty:
            raise _Unavailable
        opts = f"{{'directory': <true>, 'handle_token': <'moshpit{secrets.token_hex(6)}'>}}"
        try:
            rc, out = _run([gdbus, "call", *PORTAL, "--object-path", "/org/freedesktop/portal/desktop",
                            "--method", "org.freedesktop.portal.FileChooser.OpenFile", "", TITLE, opts],
                           min(10.0, max(deadline - time.monotonic(), 0.01)))
        except TimeoutError:
            raise _Unavailable
        m = re.search(r"'(/[^']*)'", out)
        if rc != 0 or not m or not _HANDLE.match(m.group(1)):
            raise _Unavailable
        handle = m.group(1)
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            try:
                line = lines.get(timeout=left)
            except queue.Empty:
                raise TimeoutError
            if line is None:
                raise _Unavailable
            m = _RESPONSE.match(line)
            if not m or m.group(1) != handle:
                continue
            handle = None  # answered: nothing left to close
            if m.group(2) == "1":
                return None
            uri = _URI.search(m.group(3)) if m.group(2) == "0" else None
            if not uri:
                raise _Unavailable
            u = urlparse(uri.group(1))
            return unquote(u.path)
    except TimeoutError:
        if handle:  # the dialog is still open on the desktop: close it
            try:
                _run([gdbus, "call", *PORTAL, "--object-path", handle, "--method",
                      "org.freedesktop.portal.Request.Close"], 3)
            except TimeoutError:
                pass
        raise
    finally:
        _stop(mon)


def _tool(argv: list[str], deadline: float) -> str | None:
    """zenity or kdialog: the chosen path on stdout, exit 1 for cancel."""
    rc, out = _run(argv, max(deadline - time.monotonic(), 0.01))
    if rc == 1:
        return None
    if rc != 0:
        raise _Unavailable
    return out.strip().splitlines()[-1] if out.strip() else None


def choose_folder(timeout: float | None = None) -> str | None:
    """The chosen folder, or None if the person cancelled. Raises DialogError."""
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        raise DialogError(409, "NO_DESKTOP", "the moshpit computer has no desktop session to open a dialog on")
    if not _slot.acquire(blocking=False):
        raise DialogError(409, "FOLDER_DIALOG_BUSY", "a folder dialog is already open")
    try:
        deadline = time.monotonic() + (timeout or userconfig.fs_dialog_timeout())
        attempts = []
        if (g := _which("gdbus")) and os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
            attempts.append(lambda: _portal(g, deadline))
        if z := _which("zenity"):
            attempts.append(lambda: _tool([z, "--file-selection", "--directory", f"--title={TITLE}"], deadline))
        if k := _which("kdialog"):
            attempts.append(lambda: _tool([k, "--getexistingdirectory", str(Path.home()), "--title", TITLE], deadline))
        for attempt in attempts:
            try:
                return attempt()
            except _Unavailable:
                continue
            except TimeoutError:
                raise DialogError(408, "FOLDER_DIALOG_TIMEOUT", "nobody chose a folder in time; the dialog was closed")
        raise DialogError(409, "NO_DESKTOP", "no folder dialog is available (portal, zenity or kdialog)")
    finally:
        _slot.release()
