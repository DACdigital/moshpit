"""Open the OS folder dialog on the moshpit computer and return the path the person chose.

A browser cannot hand a server a folder path, so the server opens the dialog on its own desktop: the
xdg-desktop-portal FileChooser (through the `gdbus` CLI), then `zenity`, then `kdialog`. Nothing is installed.

This is the only module that starts the dialog processes. Every argv is fixed (no shell, no user text) and the
process gets a small environment. Each process runs in its own process group, so a timeout kills the whole group.
Output is read with a 64 KiB cap. The path that comes back is NOT checked here: the caller runs it through
`pathguard.check_dir`.

One dialog at a time (`_slot`). The slot is taken when a request starts and freed when it ends, whatever the end
is: a choice, a cancel, an error, a timeout. If the browser disconnects while the dialog is open, the request is
NOT cancelled: the dialog stays open and the slot stays held until the person closes it or the timeout (default
120 s, `fs.dialog_timeout_s`) kills it. A second request meanwhile gets FOLDER_DIALOG_BUSY.

Fallback rule: the next way (zenity, kdialog) is tried only when the one before it could not be reached at all
(the program is missing, will not start, or there is no such service). A dialog that was shown and answered, even
with a cancel or an error code, is never followed by a second dialog.
"""

import logging
import os
import queue
import re
import secrets
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import unquote, urlparse

from moshpit import neutral, userconfig

log = logging.getLogger(__name__)

ENV_KEYS = ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "HOME", "LANG")
MAX_STDERR = 4096
# What GTK and Qt print when they cannot reach the display. Zenity then exits 1, the same code as a cancel.
_DISPLAY_ERROR = re.compile(r"cannot open display|unable to init server|could not connect to display|"
                            r"no protocol specified|authorization required|failed to open display", re.I)
TITLE = "Choose the project folder"
PORTAL = ["--session", "--dest", "org.freedesktop.portal.Desktop"]
MAX_OUTPUT = 64 * 1024
_HANDLE = re.compile(r"^/org/freedesktop/portal/desktop/request/\w+/\w+$")
_RESPONSE = re.compile(r"^(\S+): org\.freedesktop\.portal\.Request\.Response \(uint32 (\d+), (.*)\)\s*$")
_URI = re.compile(r"""(['"])(file://.*?)\1""")  # GLib prints a string with an apostrophe in double quotes
_slot = threading.Lock()


class DialogError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _bad_output(why: str) -> DialogError:
    return DialogError(502, "FOLDER_DIALOG_BAD_OUTPUT", f"the folder dialog gave an answer moshpit cannot use ({why})")


class _Unavailable(Exception):
    """This way of opening a dialog cannot be reached here: try the next one."""


def _env() -> dict[str, str]:
    return {k: os.environ[k] for k in ENV_KEYS if k in os.environ}


def _which(name: str) -> str | None:
    found = shutil.which(name)
    return os.path.abspath(found) if found else None  # the dialog starts in another folder than the server


def _popen_kwargs() -> dict:
    return dict(shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_env(),
                cwd=neutral.folder(),
                start_new_session=True, text=True, encoding="utf-8", errors="surrogateescape")


def _popen(argv: list[str]):
    """The one place a dialog process starts. Tests replace this and `_stop`, never `subprocess.Popen`."""
    return subprocess.Popen(argv, **_popen_kwargs())


def _stop(p) -> None:
    """Kill the whole process group (start_new_session made the pid the group id), then reap."""
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except OSError:  # gone already, or not ours to signal: the plain kill below is the fallback
        try:
            p.kill()
        except OSError:
            pass
    try:
        p.wait(timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _run(argv: list[str], timeout: float) -> tuple[int, str, str]:
    """Run to the end, or kill at the timeout (the caller sees TimeoutError). At most MAX_OUTPUT characters are read
    from stdout. Returns (exit code, stdout, the first MAX_STDERR characters of stderr). An OSError is the start failing."""
    p = _popen(argv)
    box: list[str] = []
    err: list[str] = []

    def read():
        try:
            box.append(p.stdout.read(MAX_OUTPUT + 1))
        except (OSError, ValueError):
            box.append("")

    def read_err():
        try:
            err.append(p.stderr.read(MAX_STDERR))
            while p.stderr.read(MAX_STDERR):  # drained, so a chatty process never blocks on a full pipe
                pass
        except (OSError, ValueError):
            pass

    t = threading.Thread(target=read, daemon=True)
    t.start()
    te = threading.Thread(target=read_err, daemon=True)
    te.start()
    t.join(max(timeout, 0.01))
    if t.is_alive():
        _stop(p)
        t.join(1)
        raise TimeoutError
    out = box[0] if box else ""
    if len(out) > MAX_OUTPUT:
        _stop(p)
        raise _bad_output("too long")
    try:
        rc = p.wait(timeout=2)
    except subprocess.TimeoutExpired:
        _stop(p)
        rc = -9
    te.join(1)  # the process has ended: its stderr is at EOF
    return rc, out or "", err[0] if err else ""


def _uri_to_path(m: str) -> str:
    uri = _URI.search(m)
    if not uri:
        raise _bad_output("no file address")
    return unquote(urlparse(uri.group(2)).path, errors="surrogateescape")  # %FF stays a lone surrogate: PATH_INVALID


def _portal(gdbus: str, deadline: float) -> str | None:
    """The portal FileChooser. The Response signal is read with `gdbus monitor`, started before the call."""
    lines: queue.Queue = queue.Queue()
    try:
        mon = _popen([gdbus, "monitor", *PORTAL])
    except OSError:  # the first start of this attempt failed: the portal cannot be reached
        raise _Unavailable from None

    def pump():
        first = True
        for line in iter(lambda: mon.stdout.readline(MAX_OUTPUT), ""):
            if first or "Request.Response" in line:  # the rest of the bus traffic is not ours: never queued
                lines.put(line)
            first = False
        lines.put(None)

    threading.Thread(target=pump, daemon=True).start()
    handle = None
    try:
        try:
            if lines.get(timeout=5) is None:
                raise _Unavailable
        except queue.Empty:
            raise _Unavailable from None
        opts = f"{{'directory': <true>, 'handle_token': <'moshpit{secrets.token_hex(6)}'>}}"
        try:
            rc, out, _ = _run([gdbus, "call", *PORTAL, "--object-path", "/org/freedesktop/portal/desktop",
                               "--method", "org.freedesktop.portal.FileChooser.OpenFile", "", TITLE, opts],
                              min(10.0, max(deadline - time.monotonic(), 0.01)))
        except TimeoutError:
            raise _Unavailable from None
        except OSError:  # the call would not start: no answer yet, so the next way is allowed
            raise _Unavailable from None
        m = re.search(r"'(/[^']*)'", out)
        if rc != 0 or not m or not _HANDLE.match(m.group(1)):
            raise _Unavailable
        handle = m.group(1)  # from here on the portal has answered: no other dialog follows
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            try:
                line = lines.get(timeout=left)
            except queue.Empty:
                raise TimeoutError from None
            if line is None:
                raise DialogError(502, "FOLDER_DIALOG_FAILED", "the desktop portal stopped answering")
            m = _RESPONSE.match(line)
            if not m or m.group(1) != handle:
                continue
            handle = None  # answered: nothing left to close
            if m.group(2) in ("1", "2"):  # 1 = the person cancelled, 2 = the portal ended it: the field stays as it was
                return None
            if m.group(2) != "0":
                raise _bad_output("unknown response code")
            return _uri_to_path(m.group(3))
    except (TimeoutError, DialogError):
        if handle:  # the dialog may still be open on the desktop: close it
            try:
                _run([gdbus, "call", *PORTAL, "--object-path", handle, "--method",
                      "org.freedesktop.portal.Request.Close"], 3)
            except (OSError, DialogError):  # OSError: the Close would not start (TimeoutError is one). The answer stays
                pass  # the timeout or the error, never a reason for another dialog
        raise
    finally:
        _stop(mon)


def _tool(argv: list[str], deadline: float) -> str | None:
    """zenity or kdialog: the chosen path on stdout (one line), exit 1 for cancel."""
    try:
        rc, out, err = _run(argv, max(deadline - time.monotonic(), 0.01))
    except TimeoutError:
        raise
    except OSError:  # the first start of this attempt failed: the program cannot be reached
        raise _Unavailable from None
    if rc == 1:
        if _DISPLAY_ERROR.search(err):  # GTK exits 1 when it cannot open the display: that is an error, not a cancel
            raise DialogError(502, "FOLDER_DIALOG_FAILED", "the folder dialog could not open on the desktop display")
        return None
    if rc != 0:
        raise _Unavailable
    if out.endswith("\n"):
        out = out[:-1]
    if not out:
        return None
    if "\n" in out or "\r" in out:
        raise _bad_output("more than one line")
    try:
        out.encode("utf-8")  # surrogateescape turned bytes that are not UTF-8 into lone surrogates
    except UnicodeEncodeError:
        raise _bad_output("not UTF-8") from None
    return out


def choose_folder(timeout: float | None = None) -> str | None:
    """The chosen folder, or None if the person cancelled. Raises DialogError."""
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        raise DialogError(409, "NO_DESKTOP", "the moshpit computer has no desktop session to open a dialog on")
    if not _slot.acquire(blocking=False):
        raise DialogError(409, "FOLDER_DIALOG_BUSY", "a folder dialog is already open")
    try:
        try:
            deadline = time.monotonic() + (timeout or userconfig.fs_dialog_timeout())
        except userconfig.ConfigError as e:
            log.warning("invalid fs.dialog_timeout_s in the config file: %s", e)
            raise DialogError(409, "FS_DIALOG_TIMEOUT_INVALID", "The `fs.dialog_timeout_s` setting in the config file is not "
                              "valid: it must be a number of seconds above 0 and up to 600. Fix the config file; "
                              "moshpit will not guess.") from None
        try:
            neutral.folder()  # said as it is, not as "no dialog tool"
        except neutral.Refused as e:
            raise DialogError(502, "FOLDER_DIALOG_FAILED", e.reason) from None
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
            except TimeoutError as err:  # before OSError: TimeoutError is one
                raise DialogError(504, "FOLDER_DIALOG_TIMEOUT",
                                  "nobody chose a folder in time; the dialog was closed") from err
            except OSError:  # not a reason for another dialog either: it ends here as an error
                raise DialogError(502, "FOLDER_DIALOG_FAILED", "the folder dialog failed") from None
            except _Unavailable:  # the ONLY reason to try the next tool; a failed first start is turned into it inside
                continue
        raise DialogError(409, "NO_DESKTOP", "no folder dialog is available (portal, zenity or kdialog)")
    finally:
        _slot.release()
