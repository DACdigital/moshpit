"""What holds an automatic start, and what lifts it. Checked and lifted here, and only here.

Two things hold a start. A person's stop: Kill the amps (every start in the project), a stopped lead run (the lead
only) or a stopped builder run (its task only); it is stored, so it survives a server restart. And a paused
dispatcher. A person's own start passes both.
"""

import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime

from moshpit import db

PROJECT, LEAD = "project", "lead"
STOPPED, HELD = "START_STOPPED", "START_HELD"
CODES = (STOPPED, HELD)
VIA = "stop"  # the `via` of the transition that sets a task aside

_person: ContextVar[list | None] = ContextVar("moshpit_person", default=None)


@contextmanager
def by_person():
    """Starts made inside are a person's own. Tasks created inside keep the context, so the mark ends with the block:
    a run started here must not make its later follow-ups a person's."""
    mark = [True]
    token = _person.set(mark)
    try:
        yield
    finally:
        mark[0] = False
        _person.reset(token)


def asked() -> bool:
    mark = _person.get()
    return bool(mark and mark[0])


def stop(c: sqlite3.Connection, pid: str, scope: str) -> None:
    c.execute("INSERT INTO start_stop (project_id, scope, stopped_at) VALUES (?,?,?)"
              " ON CONFLICT(project_id, scope) DO UPDATE SET stopped_at = excluded.stopped_at", (pid, scope, db.now()))
    if scope == PROJECT:  # a new Kill ends what a person had lifted
        c.execute("DELETE FROM stop_lift WHERE project_id = ?", (pid,))


def stopped_at(c: sqlite3.Connection, pid: str) -> str | None:
    """When the project was stopped (the latest stop), else None."""
    return c.execute("SELECT MAX(stopped_at) FROM start_stop WHERE project_id = ?", (pid,)).fetchone()[0]


def killed(c: sqlite3.Connection, pid: str) -> bool:
    """Kill the amps holds for the project."""
    return bool(c.execute("SELECT 1 FROM start_stop WHERE project_id = ? AND scope = ?", (pid, PROJECT)).fetchone())


def lift(c: sqlite3.Connection, pid: str) -> None:
    """A person started the lead: the project is not stopped any more."""
    c.execute("DELETE FROM start_stop WHERE project_id = ?", (pid,))
    c.execute("DELETE FROM stop_lift WHERE project_id = ?", (pid,))


def stop_work(c: sqlite3.Connection, pid: str, task_id: str) -> None:
    """A person stopped the run working on a task: nothing starts on that task until a person does."""
    c.execute("INSERT OR REPLACE INTO stop_task (project_id, task_id, stopped_at) VALUES (?,?,?)",
              (pid, task_id, db.now()))


def work_stopped_at(c: sqlite3.Connection, pid: str, task_id: str | None) -> str | None:
    row = c.execute("SELECT stopped_at FROM stop_task WHERE project_id = ? AND task_id = ?", (pid, task_id)).fetchone()
    return row[0] if row else None


def lift_work(c: sqlite3.Connection, pid: str, task_id: str) -> None:
    """A person started work on one task: no stop holds that task now, and only that one."""
    c.execute("DELETE FROM stop_task WHERE project_id = ? AND task_id = ?", (pid, task_id))
    if killed(c, pid):
        c.execute("INSERT OR IGNORE INTO stop_lift (project_id, task_id) VALUES (?,?)", (pid, task_id))


def message(at: str, everything: bool = True) -> str:
    rest = "Nothing starts until you start the lead." if everything else \
        "The lead stays stopped until you start it. Other agents can still start; check Runs."
    return f"Stopped by you at {_clock(at)}. {rest}"


def note(at: str) -> str:
    """Why a task is set aside: what its card and the lead's digest show."""
    return f"Stopped by you at {_clock(at)}"


def _clock(at: str) -> str:
    return f"{datetime.fromisoformat(at).astimezone():%H:%M}"


def line(c: sqlite3.Connection, pid: str) -> str | None:
    """What to tell the person about a stopped project, else None."""
    at = stopped_at(c, pid)
    return message(at, killed(c, pid)) if at else None


def blocked(c: sqlite3.Connection, pid: str, *, task_id: str | None, lead: bool, person: bool,
            handoff: bool) -> tuple[str, str] | None:
    """Why this start must not happen, as (code, message), else None. A hand-off replaces a live run and adds none,
    so a pause lets it through; a stop does not."""
    if person:
        return None
    at, everything = stopped_at(c, pid), killed(c, pid)
    lifted = everything and c.execute("SELECT 1 FROM stop_lift WHERE project_id = ? AND task_id = ?",
                                      (pid, task_id)).fetchone()
    if at and ((everything and not lifted) or lead):
        return STOPPED, message(at, everything)
    if own := work_stopped_at(c, pid, task_id):
        return STOPPED, f"{note(own)}: {task_id} waits until a person starts it"
    if not handoff and c.execute("SELECT 1 FROM dispatch_state WHERE project_id = ? AND paused_at IS NOT NULL",
                                 (pid,)).fetchone():
        return HELD, "dispatch is paused: nothing starts on its own until a person resumes it"
    return None


async def person_request():
    """FastAPI dependency of the routes where a person starts, resumes, sends or assigns work."""
    with by_person():
        yield
