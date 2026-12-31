"""A merge held until another task has merged: the answer for a merge that must wait while its builder has nothing to
change. The gate closes without a rejection, so the approval of the commit keeps counting and no new round begins."""

import sqlite3

from moshpit import db
from moshpit.gates.errors import GateError


def held(c: sqlite3.Connection, pid: str) -> dict[str, str]:
    """{task in review whose merge is held: the task it waits for}."""
    return {r["task_id"]: r["waits_for"] for r in c.execute(
        "SELECT h.task_id, h.waits_for FROM merge_hold h JOIN task t ON t.project_id = h.project_id AND"
        " t.id = h.task_id WHERE h.project_id = ? AND t.status = 'review'", (pid,))}


def check(c: sqlite3.Connection, pid: str, tid: str, until: str | None) -> str:
    """The task to wait for. Refuses a hold that could never end."""
    row = c.execute("SELECT status FROM task WHERE project_id = ? AND id = ?", (pid, until)).fetchone()
    if not until or not row:
        raise GateError(422, "HOLD_UNKNOWN_TASK", f"a hold names the task to wait for; there is no task '{until}'")
    if row["status"] == "cancelled" or until == tid:
        raise GateError(422, "HOLD_NEVER_ENDS", f"{tid} cannot wait for {until}: it is cancelled or the same task")
    waits = dict(c.execute("SELECT task_id, waits_for FROM merge_hold WHERE project_id = ?", (pid,)).fetchall())
    seen: set[str] = set()
    at = until
    while at in waits and at not in seen:
        seen.add(at)
        at = waits[at]
        if at == tid:
            raise GateError(422, "HOLD_CYCLE", f"the task named already waits for {tid}")
    return until


def store(c: sqlite3.Connection, pid: str, tid: str, until: str, *, gate_id: str, by: str, note: str | None) -> None:
    c.execute("INSERT OR REPLACE INTO merge_hold (project_id, task_id, waits_for, gate_id, by, note, created_at)"
              " VALUES (?,?,?,?,?,?,?)", (pid, tid, until, gate_id, by, note, db.now()))


def end(c: sqlite3.Connection, pid: str, tid: str) -> None:
    c.execute("DELETE FROM merge_hold WHERE project_id = ? AND task_id = ?", (pid, tid))
