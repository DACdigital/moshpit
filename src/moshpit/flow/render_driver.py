"""The render driver: runs INSIDE the render sandbox, in its own network namespace, with the private profile dir as
its working dir (see render.py).

moshpit wrote the mockup bytes to `page.html` in that dir before the sandbox started. The driver reads them once,
serves them at http://mockup.invalid/<name> from a loopback server in the namespace (mockup_server.serve_one: one
path, one Host, the mockup CSP), and starts Chrome there with that one name mapped to the server and every other
name to nothing. The namespace has no network but its own loopback, so neither the server nor Chrome can reach a
host address. Chrome draws into `shot.png`; the host reads it after the sandbox ended.

It prints one JSON line: {"timed_out": true}, {"error": "<key>"} or {"log": "<the tail of Chrome's output>"}."""

import argparse
import json
import os
import signal
import tempfile
import time
from pathlib import Path

from moshpit import sandbox
from moshpit.flow.mockup_server import MOCKUP_HOST, ServerError, serve_one
from moshpit.safe_read import ReadError, read_bytes_safe, read_text_safe

PAGE = "page.html"
SHOT = "shot.png"
LOG_CHARS = 2000


def drive(job: dict) -> dict:
    """Serve the page and let Chrome draw it. `job`: name, chrome, size, timeout, grace, max_bytes."""
    here = Path.cwd()
    try:
        body = read_bytes_safe(here / PAGE, max_bytes=job["max_bytes"])
    except ReadError:
        return {"error": "read"}
    try:
        with serve_one(job["name"], body) as port, tempfile.TemporaryDirectory(prefix="moshpit-render-") as tmp:
            # One name maps to this server and every other name or address (127.0.0.1 on any port, localhost,
            # [::1]) maps to nothing. --no-sandbox: Chrome's own sandbox needs namespaces the render sandbox does
            # not give; the render sandbox is the boundary.
            cmd = [job["chrome"], "--headless=new", "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
                   "--no-first-run", "--disable-extensions",
                   f"--host-resolver-rules=MAP {MOCKUP_HOST} 127.0.0.1:{port}, MAP * ~NOTFOUND",
                   f"--user-data-dir={here / 'chrome'}", f"--window-size={job['size'][0]},{job['size'][1]}",
                   "--virtual-time-budget=2000", f"--screenshot={here / SHOT}", f"http://{MOCKUP_HOST}/{job['name']}"]
            # The output goes to a file outside the profile, not a pipe: a pipe stays open while any Chrome helper
            # lives. LC_CTYPE: python sets it in its own env in the C locale (PEP 538); Chrome gets the runner's env.
            log = Path(tmp) / "chrome.log"
            env = {k: v for k, v in os.environ.items() if k != "LC_CTYPE"}
            with log.open("wb") as out:
                proc = sandbox.spawn_group(cmd, cwd=here, stdout=out, env=env)
            end = time.monotonic() + job["timeout"]
            while proc.poll() is None and time.monotonic() < end:
                time.sleep(0.05)
            timed_out = proc.poll() is None
            _stop(proc, job["grace"])
            if timed_out:
                return {"timed_out": True}
            try:
                text = read_text_safe(log, default="", errors="replace")
            except ReadError:
                text = ""
            return {"log": text.strip()[-LOG_CHARS:]}
    except ServerError:
        return {"error": "server"}


def _stop(proc, grace: float) -> None:
    """SIGTERM the group, so Chrome can exit cleanly, then SIGKILL it whatever the leader did (a helper may ignore
    SIGTERM), and reap the leader."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        pass
    end = time.monotonic() + grace
    while proc.poll() is None and time.monotonic() < end:
        time.sleep(0.05)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    proc.wait()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="moshpit.flow.render_driver")
    ap.add_argument("--render", required=True, help="JSON job (runs inside the render sandbox)")
    a = ap.parse_args(argv)
    try:
        res = drive(json.loads(a.render))
    except Exception:  # a fixed key: no text from the sandbox reaches the user through it
        res = {"error": "broke"}
    print(json.dumps(res))
    return 0
