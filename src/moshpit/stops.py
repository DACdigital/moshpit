"""A person's stop: Kill the amps, or stopping the lead run. It holds until a person starts the lead again.

Stored in the database, so it survives a server restart: one row per stopped project and scope ('project' is Kill
the amps, 'lead' a stopped lead run), and one per worker a person stopped (`work`: its task, else its agent). Only a
person's start from the screens lifts a stop, and only once the run is really up.

`decision` carries the Kill count of the moment a step decided to start something, so a Kill pressed between the
decision and the start refuses it.
"""

import asyncio
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from datetime import datetime

from moshpit import db

PROJECT, LEAD = "project", "lead"
STOPPED = "START_STOPPED"

_decision: ContextVar[list | None] = ContextVar("moshpit_decision", default=None)


@contextmanager
def decision(kills: int):
    """Starts made inside were decided when `kills` Kill presses had been made. Tasks created inside keep the context,
    so the mark ends with the block: a run started here must not date its later follow-ups back."""
    mark = [kills, True]
    token = _decision.set(mark)
    try:
        yield
    finally:
        mark[1] = False
        _decision.reset(token)


def dated_task(coro, kills: int) -> asyncio.Task:
    """A background step as a task that carries its decision, ended with the task. The coroutine stays as it is."""
    mark = [kills, True]
    context = copy_context()
    context.run(_decision.set, mark)
    task = asyncio.create_task(coro, context=context)
    task.add_done_callback(lambda _: mark.__setitem__(1, False))
    return task


def decided(now: int) -> int:
    """The Kill count of the running decision, else `now`."""
    mark = _decision.get()
    return mark[0] if mark and mark[1] else now


def stop(c: sqlite3.Connection, pid: str, scope: str) -> None:
    c.execute("INSERT INTO start_stop (project_id, scope, stopped_at) VALUES (?,?,?)"
              " ON CONFLICT(project_id, scope) DO UPDATE SET stopped_at = excluded.stopped_at", (pid, scope, db.now()))


def stopped_at(c: sqlite3.Connection, pid: str) -> str | None:
    """When the project was stopped (the latest stop), else None."""
    return c.execute("SELECT MAX(stopped_at) FROM start_stop WHERE project_id = ?", (pid,)).fetchone()[0]


def killed(c: sqlite3.Connection, pid: str) -> bool:
    """Kill the amps holds for the project: nothing picks its stopped work up again by itself."""
    return bool(c.execute("SELECT 1 FROM start_stop WHERE project_id = ? AND scope = ?", (pid, PROJECT)).fetchone())


def lift(c: sqlite3.Connection, pid: str) -> None:
    """A person started the lead: the project is not stopped any more."""
    c.execute("DELETE FROM start_stop WHERE project_id = ?", (pid,))


def stop_work(c: sqlite3.Connection, pid: str, work: str) -> None:
    c.execute("INSERT OR REPLACE INTO stop_work (project_id, work, stopped_at) VALUES (?,?,?)", (pid, work, db.now()))


def lift_work(c: sqlite3.Connection, pid: str, work: str) -> None:
    c.execute("DELETE FROM stop_work WHERE project_id = ? AND work = ?", (pid, work))


def refusal(c: sqlite3.Connection, pid: str, *, work: str, lead: bool) -> str | None:
    """What a caller who is not the person at the screen is told when it asks for a stopped run again, else None."""
    own = c.execute("SELECT stopped_at FROM stop_work WHERE project_id = ? AND work = ?", (pid, work)).fetchone()
    at = own[0] if own else stopped_at(c, pid) if lead or killed(c, pid) else None
    return f"Stopped by the user at {_clock(at)}. Only the user can start it again, in the moshpit UI." if at else None


def _clock(at: str) -> str:
    return f"{datetime.fromisoformat(at).astimezone():%H:%M}"


def message(at: str) -> str:
    return f"Stopped by you at {_clock(at)}. The lead stays stopped until you start it. Other agents can still start; check Runs."
