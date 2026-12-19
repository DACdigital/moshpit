"""Render an HTML mockup to a PNG with headless Chrome. The page comes from a loopback server for this one render
(never file://), with the UI CSP; the network is blocked."""

import glob
import os
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path

from moshpit.flow.mockup_server import is_plain_name, ServerError, serve_folder
from moshpit.privacy import minimal_env, scrub_paths
from moshpit.safe_read import read_text_safe

DESKTOP = (1440, 900)
PHONE = (390, 844)
TIMEOUT_S = 30
TERM_GRACE_S = 2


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


def render_png(html: Path, png: Path, size: tuple[int, int] = DESKTOP) -> None:
    chrome = find_chrome()
    if not chrome:
        raise RenderError("no Chrome or Chromium found (set MOSHPIT_CHROME)")
    png.parent.mkdir(parents=True, exist_ok=True)
    png.unlink(missing_ok=True)  # a failed render must not leave an old picture
    if not is_plain_name(html.name):
        raise RenderError("the mockup file name is not a plain name")
    try:
        with serve_folder(html.resolve().parent) as base:
            _run_chrome(chrome, f"{base}/{html.name}", html, png, size)
    except ServerError:
        raise RenderError("the local render server could not start") from None


def _run_chrome(chrome: str, url: str, html: Path, png: Path, size: tuple[int, int]) -> None:
    with tempfile.TemporaryDirectory(prefix="moshpit-chrome-") as profile:
        # Every name but the loopback IP maps to nothing, so the page can reach no host but this render's server.
        cmd = [chrome, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
               "--disable-extensions", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
               f"--user-data-dir={profile}", f"--window-size={size[0]},{size[1]}",
               "--virtual-time-budget=2000", f"--screenshot={png}", url]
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
        if not png.exists() or png.stat().st_size == 0:
            # the log tail is user-visible: the profile and HTML dirs are replaced by name (they may be outside
            # home, where scrub_paths does nothing), then scrub_paths takes the home prefix
            text = read_text_safe(log, default="", errors="replace").strip()
            for d, label in ((profile, "<profile>"), (str(html.resolve().parent), "<html-dir>")):
                text = text.replace(d, label)  # before the cut, so a path is not split in half
            raise RenderError(f"Chrome made no screenshot: {scrub_paths(text[-200:])}")
