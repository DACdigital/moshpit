"""Render an HTML mockup to a PNG with headless Chrome. The page comes from a loopback server for this one render
(never file://), with the UI CSP. Chrome resolves one host name (mockup.invalid, to that server) and nothing else:
no other loopback port, no other host, no network.

The mockup is named by moshpit's own code (the repo, the version folder, a plain name), never by a path an agent
wrote. Its bytes are read once, by a descriptor walk that refuses every link below the repo, and the server serves
exactly those bytes."""

import glob
import os
import shutil
import signal
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path

from moshpit.flow.mockup_server import MOCKUP_HOST, ServerError, is_plain_name, serve_one
from moshpit.privacy import minimal_env, scrub_paths
from moshpit.safe_read import ReadError, read_bytes_safe, read_bytes_under, read_text_safe, unlink_under, write_bytes_under

DESKTOP = (1440, 900)
PHONE = (390, 844)
TIMEOUT_S = 30
TERM_GRACE_S = 2
MAX_HTML_BYTES = 16 * 1024 * 1024
MAX_PNG_BYTES = 32 * 1024 * 1024


class RenderError(Exception):
    pass


def find_chrome() -> str | None:
    """MOSHPIT_CHROME, then Chrome or Chromium on PATH, then a Playwright chromium."""
    env = os.environ.get("MOSHPIT_CHROME")
    if env and Path(env).exists():
        return env
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    pw = sorted(glob.glob(str(Path.home() / ".cache/ms-playwright/chromium-*/chrome-linux*/chrome")))
    return pw[-1] if pw else None


def render_png(repo: Path, folder: Sequence[str], name: str, png_name: str, size: tuple[int, int] = DESKTOP) -> None:
    """Render `repo/<folder...>/<name>` to `repo/<folder...>/<png_name>`. `folder` and both names come from
    moshpit's code. Chrome draws into a private folder; the picture is read from there and placed by
    `write_bytes_under`, so no link in the design folder is followed on the way in or out."""
    chrome = find_chrome()
    if not chrome:
        raise RenderError("no Chrome or Chromium found (set MOSHPIT_CHROME)")
    if (not is_plain_name(name) or not is_plain_name(png_name)
            or any(p in ('', '.', '..') or '/' in p for p in folder)):
        raise RenderError("the mockup file name is not a plain name")
    try:
        body = read_bytes_under(repo, folder, name, max_bytes=MAX_HTML_BYTES)
    except ReadError as e:  # a fixed sentence and the error type: no path, no file text
        raise RenderError(f"the mockup cannot be read ({type(e).__name__}): a link, a missing file or not a plain file") from None
    try:
        unlink_under(repo, folder, png_name)  # a failed render must not leave an old picture
    except ReadError:
        raise RenderError("the old picture cannot be removed") from None
    try:
        with serve_one(name, body) as port:
            picture = _run_chrome(chrome, port, name, repo, size)
    except ServerError:
        raise RenderError("the local render server could not start") from None
    try:
        write_bytes_under(repo, folder, png_name, picture)
    except (ReadError, OSError):
        raise RenderError("the picture cannot be saved: a link or a folder is in the way, or the disk refuses") from None


def _run_chrome(chrome: str, port: int, name: str, repo: Path, size: tuple[int, int]) -> bytes:
    """Run Chrome on the served page and return the PNG bytes. The picture is made in the private (0700) profile
    folder, which only this process and Chrome can write."""
    with tempfile.TemporaryDirectory(prefix="moshpit-chrome-") as profile:
        png = Path(profile) / "shot.png"
        # One name maps to this render's server and every other name or address (127.0.0.1 on any port, 127.0.0.2,
        # localhost, [::1]) maps to nothing, so no navigation or request can reach another server.
        cmd = [chrome, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
               "--disable-extensions", f"--host-resolver-rules=MAP {MOCKUP_HOST} 127.0.0.1:{port}, MAP * ~NOTFOUND",
               f"--user-data-dir={profile}", f"--window-size={size[0]},{size[1]}",
               "--virtual-time-budget=2000", f"--screenshot={png}", f"http://{MOCKUP_HOST}/{name}"]
        # Output goes to a file, not a pipe: a pipe stays open while any Chrome helper process lives, and
        # waiting for it would hold the render until the time limit although the picture is long written.
        # Own process group, so the helpers are stopped with Chrome.
        log = Path(profile) / "chrome.log"
        with log.open("wb") as out:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True,
                                    env=minimal_env())
            try:
                proc.wait(timeout=TIMEOUT_S)
            except subprocess.TimeoutExpired:
                raise RenderError(f"Chrome timed out after {TIMEOUT_S}s")
            finally:
                # SIGTERM first, so Chrome can exit cleanly, then SIGKILL to the whole group whatever the
                # leader did: a helper may ignore SIGTERM and outlive it. ProcessLookupError: group already gone.
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=TERM_GRACE_S)
                except subprocess.TimeoutExpired:
                    pass
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()  # reap, so no zombie is left
        try:
            picture = read_bytes_safe(png, max_bytes=MAX_PNG_BYTES)
        except ReadError:
            picture = b""
        if picture:
            return picture
        # the log tail is user-visible: the profile and repo dirs are replaced by name (they may be outside
        # home, where scrub_paths does nothing), then scrub_paths takes the home prefix
        text = read_text_safe(log, default="", errors="replace").strip()
        for d, label in ((profile, "<profile>"), (str(repo.resolve()), "<repo>"), (str(repo), "<repo>")):
            text = text.replace(d, label)  # before the cut, so a path is not split in half
        raise RenderError(f"Chrome made no screenshot: {scrub_paths(text[-200:])}")
