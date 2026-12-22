"""Render an HTML mockup to a PNG with headless Chrome. The page comes from a loopback server for this one render
(never file://), with the UI CSP. Chrome resolves one host name (mockup.invalid, to that server) and nothing else:
no other loopback port, no other host, no network.

The mockup is named by moshpit's own code (the repo, the version folder, a plain name), never by a path an agent
wrote. Its bytes are read once, by a descriptor walk that refuses every link below the repo, and the server serves
exactly those bytes.

Chrome and the server run in one render sandbox (the runner, kind "render"): its own network namespace, whose only
network is its own loopback. render_driver.py runs there; this side writes the bytes in, reads the picture out."""

import glob
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

from moshpit import sandbox
from moshpit.flow.mockup_server import is_plain_name
from moshpit.flow.render_driver import PAGE, SHOT
from moshpit.privacy import hide_paths, scrub_paths
from moshpit.safe_read import ReadError, read_bytes_safe, read_bytes_under, unlink_under, write_bytes_under

DESKTOP = (1440, 900)
PHONE = (390, 844)
TIMEOUT_S = 30
TERM_GRACE_S = 2
DRIVER_MARGIN_S = 15  # the driver's python start-up and the server's stop, on top of Chrome's own limit
MAX_HTML_BYTES = 16 * 1024 * 1024
MAX_PNG_BYTES = 32 * 1024 * 1024
MAX_OUTPUT = 200_000
DRIVER_ERRORS = {"server": "the local render server could not start",
                 "read": "the mockup could not be read in the render sandbox",
                 "broke": "the render driver broke"}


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
    picture = _run_in_sandbox(chrome, body, name, repo, size)
    try:
        write_bytes_under(repo, folder, png_name, picture)
    except (ReadError, OSError):
        raise RenderError("the picture cannot be saved: a link or a folder is in the way, or the disk refuses") from None


def _run_in_sandbox(chrome: str, body: bytes, name: str, repo: Path, size: tuple[int, int]) -> bytes:
    """Run the render driver in the render sandbox and return the PNG bytes. The profile dir is private (0700) and
    new; the bytes go into it as a new file before the sandbox starts (the runner has no stdin for a command), and
    it is the sandbox's only writable dir. After the sandbox ended, the picture is read from it without following a
    link."""
    with tempfile.TemporaryDirectory(prefix="moshpit-chrome-") as profile:
        try:
            write_bytes_under(profile, (), PAGE, body)
        except (ReadError, OSError):
            raise RenderError("the mockup cannot be handed to the render sandbox") from None
        job = {"name": name, "chrome": chrome, "size": list(size), "timeout": TIMEOUT_S, "grace": TERM_GRACE_S,
               "max_bytes": MAX_HTML_BYTES}
        # `-I` and the package by path, as in mobilecheck.run_project: nothing in the cwd is imported.
        install = str(Path(__file__).resolve().parents[2])
        driver = ("import sys; sys.path.insert(0, sys.argv[1]); from moshpit.flow.render_driver import main; "
                  "sys.exit(main(sys.argv[2:]))")
        r = sandbox.run_project_command([sys.executable, "-I", "-c", driver, install, "--render", json.dumps(job)],
                                        kind="render", cwd=profile, timeout=TIMEOUT_S + TERM_GRACE_S + DRIVER_MARGIN_S,
                                        max_output=MAX_OUTPUT, term_grace=TERM_GRACE_S,
                                        ro=[*sandbox.python_runtime(), Path(chrome).resolve().parent])
        if r.limit == "timeout":
            raise RenderError(f"Chrome timed out after {TIMEOUT_S}s")
        if r.limit:
            raise RenderError(r.reason)
        try:
            res = json.loads(r.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            res = None
        if not isinstance(res, dict):
            raise RenderError("the render driver gave no answer")
        if res.get("timed_out"):
            raise RenderError(f"Chrome timed out after {TIMEOUT_S}s")
        if "error" in res:
            raise RenderError(DRIVER_ERRORS.get(str(res["error"]), DRIVER_ERRORS["broke"]))
        try:
            picture = read_bytes_safe(Path(profile) / SHOT, max_bytes=MAX_PNG_BYTES)
        except ReadError:
            picture = b""
        if picture:
            return picture
        # the log tail is user-visible: the profile and repo dirs are replaced by name (they may be outside
        # home, where scrub_paths does nothing), then every other path is hidden
        text = str(res.get("log", ""))
        for d, label in ((profile, "<profile>"), (str(repo.resolve()), "<repo>"), (str(repo), "<repo>")):
            text = text.replace(d, label)  # before the cut, so a path is not split in half
        raise RenderError(f"Chrome made no screenshot: {hide_paths(scrub_paths(text))[-200:]}")  # hide, then cut
