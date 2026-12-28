"""A browser for the project's running app, in its own sandbox beside the app's (sandbox.start_beside).

Two halves. `serve` runs in the browser's box: it waits for the app, starts Chrome and does one action per request line
on stdin. `Browser` is moshpit's side. That box shows the project's pages, so moshpit takes nothing from it on trust:
a reply must carry the random id of its request, content counts only from the app's own address, and a picture must be
a PNG of the asked size (moshpit does not decode it). A reply that breaks this closes the session.

The text of a page, a target and a filled value are written by the project and by agents: whoever stores or shows them
cleans them first. An address comes without the values of its query and without its fragment's text: a form sent with
GET would put a typed password there. `fill` says when the field was a password field: a filled value is kept only when it said False."""

import base64
import binascii
import http.client
import json
import os
import secrets
import struct
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from moshpit import commands, sandbox
from moshpit.flow import mobilecheck
from moshpit.flow.render import DESKTOP, PHONE, find_chrome

PORT = 4173  # of the app, on the private loopback of the pair: every port is free there
SIZES = {"phone": PHONE, "desktop": DESKTOP}
APP_WAIT_S = 60
ACTION_S = 30  # moshpit's limit for one action
# The box's own, so that it says "failed" first: to find the element, to act on it, and for the page that follows.
FIND_WAIT_MS, BOX_WAIT_MS = 5_000, 10_000
LOAD_WAIT_MS = 3_000  # for the pictures and frames of a page that is there; one that never comes does not fail `open`
MAX_TARGET, MAX_FILL, MAX_URL, MAX_TEXT = 500, 5_000, 2_000, 20_000
MAX_PNG_BYTES = 8 * 1024 * 1024
MAX_LINE = 256 * 1024  # a reply without a picture: the text, escaped, and its frame
WHY = {
    "bad_path": "open takes a path of the app, like /settings",
    "bad_request": "that action, size or length is not one the browser takes",
    "bad_target": "the target is not a selector the browser can read",
    "no_match": "nothing on the page matches the target",
    "several": "more than one element matches the target",
    "file_field": "file fields are not used",
    "left_app": "the page is not the app's: open a path of the app",
    "failed": "the browser could not do it",
}
START_FAILED = {"app": "the app did not start", "chrome": "the browser did not start",
                "playwright": "Playwright is not installed"}


class BrowserError(Exception):
    """There is no session: it did not start, or it is closed now. `reason` is moshpit's own text. `still_running` is
    set by a failed start whose end was not seen: call its `close` again, the app may still write in its folder."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.still_running: Browser | None = None


class Refused(Exception):
    """One action was not done; the session stays. `why` is a key of WHY, `reason` its text."""

    def __init__(self, why: str) -> None:
        super().__init__(why)
        self.why, self.reason = why, WHY[why]


class Browser:
    """One session: an app and a browser, made by `start`. Each method blocks; one caller at a time."""

    def __init__(self, pair: sandbox.Pair, url: str) -> None:
        self._pair = pair
        self._base = url

    @classmethod
    def start(cls, command: list[str], url: str, *, cwd: Path | str, app_hide: Sequence[Path | str],
              repo: Path | str | None, chrome: str | None = None,
              browser_hide: Sequence[Path | str] = ()) -> "Browser":
        """Start the app of `cwd` with `command` and a browser beside it. `command` must be the accepted one
        (commands.runnable); it and `url` hold {port}. `app_hide` are the paths the app must not read, `repo` the project's
        repository, hidden from the browser. BrowserError when there is no session."""
        chrome = chrome or find_chrome()
        if not chrome:
            raise BrowserError("no Chrome or Chromium was found")
        try:
            base, _ = mobilecheck.loopback_urls({"url": url}, PORT)
            if urlsplit(base).scheme != "http" or urlsplit(base).port != PORT:
                raise ValueError("not the app's port")
            app = commands.substitute(command, {"port": str(PORT)})
        except (ValueError, commands.CommandError):
            raise BrowserError("the start command or the address is not usable") from None
        try:
            pair = sandbox.start_beside(
                app, driver(), cwd=cwd, kind="mobile", app_hide=app_hide,
                browser_ro=[*sandbox.python_runtime(), Path(chrome).resolve().parent], browser_hide=browser_hide,
                repo=repo)
        except sandbox.BesideError as e:
            raise BrowserError(e.reason) from None
        session = cls(pair, base)
        rid = secrets.token_hex(16)
        try:
            res = session._exchange({"id": rid, "base": base, "chrome": chrome, "wait": APP_WAIT_S},
                                    APP_WAIT_S + ACTION_S, MAX_LINE)
            if res.get("ok") is not True:
                raise BrowserError(START_FAILED.get(str(res.get("why")), START_FAILED["chrome"]))
        except BrowserError as e:
            if not session.close():
                e.still_running = session
            raise
        return session

    def close(self) -> bool:
        """End both boxes. True once that is seen (sandbox.Pair.close)."""
        return self._pair.close()

    def open(self, path: str) -> str:
        """Go to `path` of the app; the address the page ended on."""
        try:
            if len(path) > MAX_URL:
                raise ValueError("too long")
            # it takes no full address, so the host and the port stay the app's; `_do` checks where the page ended
            _, urls = mobilecheck.loopback_urls({"url": self._base, "paths": [path or "/"]}, PORT)
        except ValueError:
            raise Refused("bad_path") from None
        return self._do("open", url=urls[0])["url"]

    def click(self, target: str) -> str:
        """Click the one element that the Playwright selector `target` names; the address afterwards."""
        _limit(target, MAX_TARGET)
        return self._do("click", target=target)["url"]

    def fill(self, target: str, text: str) -> bool:
        """Put `text` into the field `target`. True when it is a password field."""
        _limit(target, MAX_TARGET)
        _limit(text, MAX_FILL)
        return self._do("fill", target=target, text=text).get("secret") is not False

    def read(self) -> tuple[str, str]:
        """The address of the page and its visible text."""
        res = self._do("read", {"text": str})
        # half a character (a page can make one) cannot be stored
        return res["url"], res["text"][:MAX_TEXT].encode("utf-8", "replace").decode()

    def picture(self, size: str) -> bytes:
        """The visible screen at "phone" or "desktop" size, as PNG bytes."""
        if size not in SIZES:
            raise Refused("bad_request")
        res = self._do("picture", {"png": str}, max_line=MAX_PNG_BYTES * 4 // 3 + MAX_LINE, size=SIZES[size])
        try:
            png = base64.b64decode(res["png"], validate=True)
        except (binascii.Error, ValueError):
            raise self._wrong() from None
        head = b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR" + struct.pack(">II", *SIZES[size])
        if not png.startswith(head) or len(png) > MAX_PNG_BYTES:
            raise self._wrong()
        return png

    def _of_the_app(self, url: str) -> bool:
        try:
            got, base = urlsplit(url), urlsplit(self._base)
            return (got.scheme, got.hostname, got.port) == (base.scheme, base.hostname, base.port)
        except ValueError:  # a port that is no number
            return False

    def _shown(self, url: str) -> str:
        """An address of the app, without what was typed into it."""
        got = urlsplit(url)
        query = "&".join(f"{name}=..." if sign else name and "..."
                         for name, sign, _ in (part.partition("=") for part in got.query.split("&")))
        return urlunsplit((got.scheme, urlsplit(self._base).netloc, got.path, query, got.fragment and "..."))

    def _do(self, action: str, fields: dict[str, type] | None = None, *, max_line: int = MAX_LINE,
            **args: Any) -> dict:
        res = self._exchange({"id": secrets.token_hex(16), "action": action, **args}, ACTION_S, max_line)
        if res.get("ok") is False:
            why = res.get("why")
            if not isinstance(why, str) or why not in WHY:
                raise self._wrong()
            raise Refused(why)
        if any(not isinstance(res.get(k), t) for k, t in {"url": str, **(fields or {})}.items()):
            raise self._wrong()
        url = res["url"]
        if not (url.isascii() and url.isprintable()):  # a browser escapes the rest
            raise self._wrong()
        if not self._of_the_app(url):  # whatever came with it is from somewhere else
            raise Refused("left_app")
        res["url"] = self._shown(url)[:MAX_URL]
        return res

    def _exchange(self, request: dict, timeout: float, max_line: int) -> dict:
        """Send one request and take its reply: an object with the same id and a true or false `ok`."""
        try:
            self._pair.send((json.dumps(request) + "\n").encode(), timeout=timeout)
            line = self._pair.read_line(max_line, timeout=timeout)
        except sandbox.BesideError as e:
            raise BrowserError(f"the browser session ended: {e.reason}") from None
        try:
            res = json.loads(line)
        except (ValueError, RecursionError):
            raise self._wrong() from None
        if not isinstance(res, dict) or res.get("id") != request["id"] or not isinstance(res.get("ok"), bool):
            raise self._wrong()
        return res

    def _wrong(self) -> BrowserError:
        self.close()
        return BrowserError("the browser gave a wrong reply")


def _limit(text: str, size: int) -> None:
    if len(text) > size:
        raise Refused("bad_request")


def driver() -> list[str]:
    """The command of the browser's box. `-I` and the package by path, as in mobilecheck.run_project: nothing in the
    cwd is imported."""
    code = "import sys; sys.path.insert(0, sys.argv[1]); from moshpit.flow.browser import serve; serve()"
    return [sys.executable, "-I", "-c", code, str(Path(__file__).resolve().parents[2])]


# in the browser's box -----------------------------------------------------------------------------------

def _answers(url: str) -> bool:
    """Any reply counts, and no redirect is followed."""
    at = urlsplit(url)
    conn = http.client.HTTPConnection(at.hostname or "", at.port, timeout=2)
    try:
        conn.request("GET", at.path or "/")
        conn.getresponse()
        return True
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def _say(**reply: Any) -> None:
    sys.stdout.write(json.dumps(reply) + "\n")
    sys.stdout.flush()


class _No(Exception):
    def __init__(self, why: str) -> None:
        super().__init__(why)
        self.why = why


def _one(page: Any, target: str) -> Any:
    """The one element `target` names, and no file field or a label of one."""
    from playwright.sync_api import Error, TimeoutError

    found = page.locator(target)
    try:
        found.first.wait_for(state="attached", timeout=FIND_WAIT_MS)
        count = found.count()
    except TimeoutError:
        raise _No("no_match") from None
    except Error:
        raise _No("bad_target") from None
    if count > 1:
        raise _No("several")
    if found.evaluate("e => [e, e.control, e.closest('label')?.control].some(c => c && c.type === 'file')"):
        raise _No("file_field")
    return found


def _act(page: Any, job: dict) -> dict:
    action = job["action"]
    if action == "open":
        page.goto(job["url"], wait_until="domcontentloaded")
    elif action == "click":
        _one(page, job["target"]).click()
    elif action == "fill":
        field = _one(page, job["target"])
        hidden = field.evaluate("e => (e.control || e).type === 'password'")
        field.fill(job["text"])
        return {"secret": hidden}
    elif action == "read":
        return {"text": page.locator("body").inner_text()[:MAX_TEXT]}
    elif action == "picture":
        width, height = job["size"]
        page.set_viewport_size({"width": width, "height": height})
        try:
            return {"png": base64.b64encode(page.screenshot()).decode()}
        finally:
            page.set_viewport_size({"width": DESKTOP[0], "height": DESKTOP[1]})
    return {}


def _settle(page: Any) -> None:
    """Give a navigation that an action started the time to arrive."""
    from playwright.sync_api import Error

    try:
        page.wait_for_timeout(200)
        page.wait_for_load_state("load", timeout=LOAD_WAIT_MS)
    except Error:
        pass


def serve() -> None:
    """The driver. Nothing but replies leaves it: the two boxes share one log and the app can read it, so this box's
    error output, Chrome's too, goes nowhere."""
    os.dup2(os.open(os.devnull, os.O_WRONLY), 2)
    hello = json.loads(sys.stdin.readline())
    end = time.monotonic() + hello["wait"]
    while not _answers(hello["base"]):
        if time.monotonic() >= end:
            _say(id=hello["id"], ok=False, why="app")
            return
        time.sleep(0.2)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        _say(id=hello["id"], ok=False, why="playwright")
        return

    with sync_playwright() as pw:
        try:
            chrome = pw.chromium.launch(executable_path=hello["chrome"], args=["--no-sandbox"])
        except Exception:
            _say(id=hello["id"], ok=False, why="chrome")
            return
        context = chrome.new_context(viewport={"width": DESKTOP[0], "height": DESKTOP[1]}, accept_downloads=False)
        context.set_default_timeout(BOX_WAIT_MS)
        page = context.new_page()
        context.on("page", lambda other: other.close())  # a window the app opens
        _say(id=hello["id"], ok=True)
        for line in sys.stdin:
            job = json.loads(line)
            try:
                got = _act(page, job)
                if job["action"] in ("open", "click"):
                    _settle(page)
                _say(id=job["id"], ok=True, url=page.url[:MAX_URL], **got)
            except _No as e:
                _say(id=job["id"], ok=False, why=e.why)
            except Exception:  # no text of the error: a page can choose it
                _say(id=job["id"], ok=False, why="failed")
