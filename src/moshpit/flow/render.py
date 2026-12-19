"""Render an HTML mockup to a PNG with headless Chrome. file:// only, the network is blocked."""

import glob
import os
import shutil
import tempfile
from pathlib import Path

from moshpit import sandbox
from moshpit.privacy import scrub_paths
from moshpit.safe_read import ReadError, read_bytes_safe

MAX_PNG_BYTES = 32 * 1024 * 1024
DESKTOP = (1440, 900)
PHONE = (390, 844)
TIMEOUT_S = 30
TERM_GRACE_S = 2
MAX_OUTPUT = 200_000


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
    with tempfile.TemporaryDirectory(prefix="moshpit-chrome-") as profile:
        shot = Path(profile) / "shot.png"  # Chrome writes here (the one writable dir), moshpit moves it to `png`
        # --no-sandbox: Chrome's own sandbox cannot nest in bubblewrap's, which already holds it (no network, own pid
        # namespace, read-only filesystem except `profile`).
        cmd = [chrome, "--headless=new", "--no-sandbox", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
               "--disable-extensions", "--host-resolver-rules=MAP * ~NOTFOUND",  # no network at all
               f"--user-data-dir={profile}", f"--window-size={size[0]},{size[1]}",
               "--virtual-time-budget=2000", f"--screenshot={shot}", html.absolute().as_uri()]
        # The runner has its own process group and kills it when Chrome's leader exits, so a helper cannot hold
        # the render until the time limit although the picture is long written.
        r = sandbox.run_project_command(cmd, kind="render", cwd=profile, timeout=TIMEOUT_S, max_output=MAX_OUTPUT,
                                        term_grace=TERM_GRACE_S,
                                        # the mockup dir as it is: the runner refuses a symlink in its path; Chrome is
                                        # the operator's, so a link to it is followed here
                                        ro=[html.absolute().parent, Path(chrome).resolve().parent])
        if r.limit == "timeout":
            raise RenderError(f"Chrome timed out after {TIMEOUT_S}s")
        if r.limit == "unavailable":
            raise RenderError(r.reason)
        # `profile` is the sandbox's read-write dir: the command can leave a symlink or a FIFO in it. Nothing is
        # written there afterwards (the log is r.output), and the picture is read with O_NOFOLLOW from a regular file.
        try:
            data = read_bytes_safe(shot, max_bytes=MAX_PNG_BYTES)
        except ReadError:
            data = b""  # missing, a link, a FIFO or too big: no picture
        if data:
            png.write_bytes(data)
        if not png.exists() or png.stat().st_size == 0:
            # the log tail is user-visible: the profile and HTML dirs are replaced by name (they may be outside
            # home, where scrub_paths does nothing), then scrub_paths takes the home prefix
            text = r.output.strip()
            for d, label in ((profile, "<profile>"), (str(html.resolve().parent), "<html-dir>")):
                text = text.replace(d, label)  # before the cut, so a path is not split in half
            raise RenderError(f"Chrome made no screenshot: {scrub_paths(text[-200:])}")
