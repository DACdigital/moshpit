"""The builders' browser sessions (flow/browser.py): one per run, started by its first call, over when the run is.

The command is the accepted one and nothing else (commands.runnable), read again at every start. A session ends after
some idle time, after its total time, on `restart` and with its run. `end` says whether the end was seen: the app may
write in the task folder until it is, so a run whose session did not end holds its folder (`held`).

The caller checks who may use a browser. Calls block; each run's calls are taken one at a time."""

import contextlib
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from moshpit import commands, sandbox
from moshpit.flow import browser, mobilecheck

IDLE_S = 10 * 60
TOTAL_S = 30 * 60
MAX_SESSIONS = 3  # of the builders, at one time
MAX_ACTIONS, MAX_PICTURES = 200, 40  # of one run
# each action, with what it takes
ARGS = {"open": ("path",), "click": ("target",), "fill": ("target", "text"), "read": (), "picture": ("size",),
        "restart": ()}

log = logging.getLogger(__name__)


class NoBrowser(Exception):
    """The run has no browser now. `reason` is moshpit's own sentence: a mark for people, never a refusal of the run."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Task:
    project_id: str
    repo: str  # the project's repository, hidden from the browser
    folder: str  # the task's worktree: the app runs there
    hide: tuple[str, ...]  # what the run must not read, so neither may its app


class _Run:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.session: Any = None
        self.folder = ""
        self.started = self.used = 0.0
        self.actions = self.pictures = 0
        self.broken = False  # its session's end was not seen


class Browsers:
    def __init__(self, db: Callable[[], contextlib.AbstractContextManager], *,
                 start: Callable[..., Any] = browser.Browser.start, clock: Callable[[], float] = time.monotonic,
                 every: float = 30.0) -> None:
        self._db, self._start_browser, self._clock, self._every = db, start, clock, every
        self._guard = threading.Lock()  # for the three below
        self._runs: dict[tuple[str, str], _Run] = {}
        self._open: set[tuple[str, str]] = set()  # runs that hold one of the MAX_SESSIONS places
        self._watching = False
        self._over: set[tuple[str, str]] = set()

    def close_off(self, key: tuple[str, str]) -> bool:
        """The run gets no browser from here on. True when it has none, so nothing is left to end; else call `end`."""
        with self._guard:
            self._over.add(key)
            return key not in self._runs

    def call(self, key: tuple[str, str], task: Task, action: str, *args: Any) -> Any:
        """Do one action in the run's browser, started first when there is none. NoBrowser when there is none to be had;
        browser.Refused when this action was not done."""
        if action not in ARGS:
            raise browser.Refused("bad_request")
        with self._guard:
            run = self._runs.setdefault(key, _Run())
        with run.lock:
            if key in self._over:  # looked at under the run's lock: also a call that waited while the run ended
                raise NoBrowser("the run has ended")
            if run.actions >= MAX_ACTIONS:
                raise NoBrowser(f"this run has used its {MAX_ACTIONS} browser actions")
            if action == "picture" and run.pictures >= MAX_PICTURES:
                raise NoBrowser(f"this run has used its {MAX_PICTURES} browser pictures")
            run.actions += 1
            run.pictures += action == "picture"
            if action == "restart" or self._too_old(run):
                self._close(key, run)  # when its end is not seen, `_start` says so
            if run.session is None or run.broken:
                self._start(key, run, task)
                if key in self._over:  # it ended while the session started
                    raise NoBrowser("the run has ended")
            run.used = self._clock()
            if action == "restart":
                return None
            try:
                return getattr(run.session, action)(*args)
            except browser.BrowserError as e:
                self._close(key, run)
                raise NoBrowser(e.reason) from None
            finally:
                run.used = self._clock()

    def end(self, key: tuple[str, str]) -> bool:
        """The run is over: end its session, after the call that is under way. False when the end was not seen."""
        with self._guard:
            self._over.add(key)
            run = self._runs.get(key)
        if run is None:
            return True
        with run.lock:
            if not self._close(key, run):
                return False
        with self._guard:
            self._runs.pop(key, None)
        return True

    def end_all(self) -> bool:
        with self._guard:
            keys = list(self._runs)
        return all([self.end(key) for key in keys])  # each one, also after one that did not end

    def held(self, *folders: str) -> bool:
        """An ended run's session in one of `folders` still has not been seen to end. It is closed again first."""
        with self._guard:
            runs = [(key, key in self._over) for key, run in self._runs.items()
                    if run.folder in folders and (key in self._over or run.broken)]
        return any([not over or not self.end(key) for key, over in runs])  # a live run's keeps holding

    def expire(self) -> None:
        """End the sessions that are idle or over their time. One that is in a call is left for the next look."""
        with self._guard:
            runs = list(self._runs.items())
        for key, run in runs:
            if run.lock.acquire(blocking=False):
                try:
                    if self._too_old(run):
                        self._close(key, run)
                finally:
                    run.lock.release()

    def _too_old(self, run: _Run) -> bool:
        now = self._clock()
        return run.session is not None and (now - run.used >= IDLE_S or now - run.started >= TOTAL_S)

    def _close(self, key: tuple[str, str], run: _Run) -> bool:
        """End the run's session, if it has one. The place is free only once the end is seen."""
        if run.session is None:
            return True
        if not run.session.close():
            run.broken = True
            log.warning("a browser session of %s/%s was not seen to end", *key)
            return False
        run.session, run.broken = None, False
        with self._guard:
            self._open.discard(key)
        return True

    def _start(self, key: tuple[str, str], run: _Run, task: Task) -> None:
        if run.broken and not self._close(key, run):
            raise NoBrowser("the last browser session could not be ended")
        command, url = self._set_up(task)
        with self._guard:
            if len(self._open) >= MAX_SESSIONS:
                raise NoBrowser(f"{MAX_SESSIONS} browsers are in use: try again later")
            self._open.add(key)
        run.folder = task.folder
        try:
            run.session = self._start_browser(command, url, cwd=task.folder, app_hide=task.hide, repo=task.repo)
        except browser.BrowserError as e:
            run.session, run.broken = e.still_running, e.still_running is not None
            if run.session is not None:  # it holds a place: the watch tries to end it
                run.started = self._clock()
                self._watch()
            raise NoBrowser(e.reason) from None
        finally:
            if run.session is None:
                with self._guard:
                    self._open.discard(key)
        run.started = self._clock()
        self._watch()

    def _set_up(self, task: Task) -> tuple[list[str], str]:
        hidden = [Path(h).resolve() for h in (task.repo, task.folder)]
        if any(Path(t).resolve().is_relative_to(h) for t in sandbox.python_runtime() for h in hidden):
            # moshpit works on its own checkout: the browser box hides these two and needs moshpit's code
            raise NoBrowser("moshpit cannot run a browser on its own checkout")
        with self._db() as conn:
            try:
                command = commands.runnable(conn, task.project_id, "mobile_start")
            except commands.CommandError as e:
                raise NoBrowser(e.message) from None
        if command is None:
            raise NoBrowser("the project has no accepted start command")
        url = mobilecheck.check_url(task.repo)
        if not url:
            raise NoBrowser("the project has no address for its app (mobile_check url in project.yaml)")
        return command, url

    def _watch(self) -> None:
        """One thread that looks for idle and old sessions while there is a session."""
        with self._guard:
            if self._watching:
                return
            self._watching = True
        threading.Thread(target=self._look, name="moshpit-browsers", daemon=True).start()

    def _look(self) -> None:
        pause = threading.Event()
        while True:
            pause.wait(self._every)
            try:
                self.expire()
            except Exception:  # the next look tries again
                log.exception("a look at the browser sessions failed")
            with self._guard:
                if not self._open:
                    self._watching = False
                    return
