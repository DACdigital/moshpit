"""What holds an automatic start, and what lifts it. Checked and lifted here, and only here.

Two things hold a start. A person's stop: Kill the amps (every start in the project), a stopped lead run (the lead
only) or a stopped worker (its work: the task, else the agent); it is stored, so it survives a server restart. And a
paused dispatcher. A person's own start, from the screens, passes both, and lifts the stop once the run is really up.

`decision` carries the Kill count of the moment a step decided to start something, so a Kill pressed between the
decision and the start refuses it.
"""

import asyncio
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from datetime import datetime
from typing import Any, Mapping

from moshpit import db

PROJECT, LEAD = "project", "lead"
STOPPED, HELD = "START_STOPPED", "START_HELD"
CODES = (STOPPED, HELD)
VIA = "stop"  # the `via` of the transition that sets a task aside

_person: ContextVar[list | None] = ContextVar("moshpit_person", default=None)
_decision: ContextVar[list | None] = ContextVar("moshpit_decision", default=None)
_own: ContextVar[bool] = ContextVar("moshpit_own", default=False)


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


@contextmanager
def by_moshpit():
    """Starts made inside are moshpit's own, also when a person's request is what led here."""
    token, own_token = _person.set(None), _own.set(True)
    try:
        yield
    finally:
        _person.reset(token)
        _own.reset(own_token)


@contextmanager
def as_own():
    """For a background step that may also run inside a person's request: a person's mark still wins."""
    token = _own.set(True)
    try:
        yield
    finally:
        _own.reset(token)


def asked() -> bool:
    mark = _person.get()
    return bool(mark and mark[0])


def own() -> bool:
    """moshpit starts this by itself and nobody waits for the answer: a background step, the dispatcher. A call with
    no mark is taken as asked for."""
    return _own.get() and not asked()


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
    context.run(_own.set, True)
    task = asyncio.create_task(coro, context=context)
    task.add_done_callback(lambda _: mark.__setitem__(1, False))
    return task


def decided(now: int) -> int:
    """The Kill count of the running decision, else `now`."""
    mark = _decision.get()
    return mark[0] if mark and mark[1] else now


def keep(c: sqlite3.Connection, pid: str, step: str, args: list) -> None:
    """A step of the flow that a stop or a pause refused: kept, and made when the hold lifts."""
    c.execute("INSERT OR IGNORE INTO held_step (project_id, step, args, held_at) VALUES (?,?,?,?)",
              (pid, step, db.dumps(args), db.now()))


def kept(c: sqlite3.Connection) -> list[sqlite3.Row]:
    """The held steps, oldest first."""
    return c.execute("SELECT project_id, step, args FROM held_step ORDER BY held_at, rowid").fetchall()


def done(c: sqlite3.Connection, row: sqlite3.Row | Mapping[str, Any]) -> None:
    c.execute("DELETE FROM held_step WHERE project_id = ? AND step = ? AND args = ?",
              (row["project_id"], row["step"], row["args"]))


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


def holds_posts(c: sqlite3.Connection, pid: str, work: str | None = None) -> bool:
    """Nothing may be posted to a git host now: Kill the amps, a paused project, or a person stopped this task. Each of them
    runs the held steps when it ends."""
    return (killed(c, pid) or work_stopped_at(c, pid, work) is not None
            or c.execute("SELECT 1 FROM dispatch_state WHERE project_id = ? AND paused_at IS NOT NULL", (pid,)).fetchone()
            is not None)


def lift(c: sqlite3.Connection, pid: str) -> None:
    """A person started the lead: the project is not stopped any more."""
    c.execute("DELETE FROM start_stop WHERE project_id = ?", (pid,))
    c.execute("DELETE FROM stop_lift WHERE project_id = ?", (pid,))


def stop_work(c: sqlite3.Connection, pid: str, work: str) -> None:
    """A person stopped a worker: nothing starts on its work (task, else agent) until a person does."""
    c.execute("INSERT OR REPLACE INTO stop_work (project_id, work, stopped_at) VALUES (?,?,?)", (pid, work, db.now()))


def work_stopped_at(c: sqlite3.Connection, pid: str, work: str | None) -> str | None:
    row = c.execute("SELECT stopped_at FROM stop_work WHERE project_id = ? AND work = ?", (pid, work)).fetchone()
    return row[0] if row else None


def work_held(c: sqlite3.Connection, pid: str, work: str) -> tuple[str | None, str | None]:
    """When the project's stop and the stop of this work that hold it now were made."""
    return _project_stop(c, pid, work, False), work_stopped_at(c, pid, work)


def lift_work(c: sqlite3.Connection, pid: str, work: str) -> None:
    """A person's run of one piece of work is up: no stop holds that work now, and only that one."""
    c.execute("DELETE FROM stop_work WHERE project_id = ? AND work = ?", (pid, work))
    if killed(c, pid):
        c.execute("INSERT OR IGNORE INTO stop_lift (project_id, task_id) VALUES (?,?)", (pid, work))


def _project_stop(c: sqlite3.Connection, pid: str, work: str | None, lead: bool) -> str | None:
    """When the project's stop that holds this start was made: a Kill holds all work a person has not lifted, a
    stopped lead run holds the lead."""
    if not lead and (not killed(c, pid) or c.execute("SELECT 1 FROM stop_lift WHERE project_id = ? AND task_id = ?",
                                                      (pid, work)).fetchone()):
        return None
    return stopped_at(c, pid)


def refusal(c: sqlite3.Connection, pid: str, *, work: str, lead: bool) -> str | None:
    """What a caller who is not the person at the screen is told when it asks for a stopped run again, else None."""
    if at := work_stopped_at(c, pid, work):
        return user_only(at)
    if not (at := _project_stop(c, pid, work, lead)):
        return None
    return user_only(at) if lead else f"Stopped by the user at {_clock(at)}. The user must start the lead in the moshpit UI first."


def user_only(at: str) -> str:
    return f"Stopped by the user at {_clock(at)}. Only the user can start it again, in the moshpit UI."


def message(at: str, everything: bool = True, say_start: bool = True) -> str:
    """`say_start` false: where the lead cannot be started, the text does not ask for it."""
    if not say_start:
        return f"Stopped by you at {_clock(at)}."
    rest = "Nothing starts until you start the lead." if everything else \
        "The lead stays stopped until you start it. Other agents can still start; check Runs."
    return f"Stopped by you at {_clock(at)}. {rest}"


def note(at: str) -> str:
    """Why a task is set aside: what its card and the lead's digest show."""
    return f"Stopped by you at {_clock(at)}"


def _clock(at: str) -> str:
    return f"{datetime.fromisoformat(at).astimezone():%H:%M}"


def line(c: sqlite3.Connection, pid: str, say_start: bool = True) -> str | None:
    """What to tell the person about a stopped project, else None."""
    at = stopped_at(c, pid)
    return message(at, killed(c, pid), say_start) if at else None


def blocked(c: sqlite3.Connection, pid: str, *, task_id: str | None, agent_id: str, lead: bool, person: bool,
            handoff: bool) -> tuple[str, str] | None:
    """Why this start must not happen, as (code, message), else None. A hand-off replaces a live run and adds none,
    so a pause lets it through; a stop does not."""
    if person:
        return None
    work = task_id or agent_id
    if at := _project_stop(c, pid, work, lead):
        return STOPPED, message(at, killed(c, pid))
    if own := work_stopped_at(c, pid, work):
        return STOPPED, f"{note(own)}: {work} waits until a person starts it"
    if not handoff and c.execute("SELECT 1 FROM dispatch_state WHERE project_id = ? AND paused_at IS NOT NULL",
                                 (pid,)).fetchone():
        return HELD, "dispatch is paused: nothing starts on its own until a person resumes it"
    return None


async def person_request():
    """FastAPI dependency of the routes where a person starts, resumes, sends or assigns work."""
    with by_person():
        yield
