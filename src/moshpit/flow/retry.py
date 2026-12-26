"""Retry review: which stuck tasks may be sent through the review step again, and how often the lead may do it.

The cause of a stuck task is the `via` of the transition that made it stuck (the audit row moshpit wrote). Only a
task that the review step stuck is retried; a builder that gave up, a hand-made stuck and every other cause are not.
That list is one allow-list here, read by the service function and by the home card."""

import json
import sqlite3

from moshpit import stops
from moshpit.flow import replan

VIA = "review step"  # what review_step_failed writes on the transition
WAITS = "waits for the test command"  # the audit action of `stuck_for_no_command`
NO_COMMAND = ("NO_TEST_COMMAND", "COMMAND_NOT_ACCEPTED")
LEAD_CAP = 2  # lead retries per task since a person last acted on it
ROUNDS_CAP = 6  # "changes" verdicts in a row at which the task stops


def stuck_via(c: sqlite3.Connection, pid: str, tid: str) -> str | None:
    """The `via` of the newest transition of the task into stuck, or None."""
    for r in c.execute("SELECT detail FROM audit_event WHERE project_id = ? AND object_type = 'task' AND object_id = ?"
                       " AND action = 'changed task status' ORDER BY rowid DESC", (pid, tid)):
        d = json.loads(r["detail"] or "{}")
        if d.get("to") == "stuck":
            return d.get("via")
    return None


def review_step_stuck(c: sqlite3.Connection, pid: str, tid: str) -> bool:
    """The task is stuck and the review step is why."""
    row = c.execute("SELECT status, status_before_stuck FROM task WHERE project_id = ? AND id = ?", (pid, tid)).fetchone()
    if not row or row["status"] != "stuck":
        return False
    via = stuck_via(c, pid, tid)  # or a person's stop took it out of review
    return via == VIA or (via == stops.VIA and row["status_before_stuck"] == "review")


def stuck_for_no_command(c: sqlite3.Connection, pid: str, tid: str) -> bool:
    """The task is stuck because no test command was accepted when its review step ran. That is written down at that
    moment (`WAITS`), and any later move of the task comes after it."""
    if not review_step_stuck(c, pid, tid):
        return False
    row = c.execute("SELECT action FROM audit_event WHERE project_id = ? AND object_type = 'task' AND object_id = ?"
                    " AND action IN ('changed task status', ?) ORDER BY id DESC LIMIT 1", (pid, tid, WAITS)).fetchone()
    return bool(row) and row["action"] == WAITS


def _by_a_person(row: sqlite3.Row) -> bool:
    """The audit row is a person's doing: their own act, or a step moshpit took because of their decision."""
    return row["actor_type"] == "human" or (json.loads(row["detail"] or "{}").get("approved_by") or {}).get("kind") == "person"


def lead_retries(c: sqlite3.Connection, pid: str, tid: str) -> int:
    """Retries by the lead on this task since a person last did anything to it (see `_by_a_person`)."""
    n = 0
    for r in c.execute("SELECT action, actor_type, detail FROM audit_event WHERE project_id = ? AND object_type = 'task'"
                       " AND object_id = ? ORDER BY id DESC", (pid, tid)):
        if _by_a_person(r):
            break
        n += r["action"] == "review retried" and r["actor_type"] == "agent"  # moshpit's own is not the lead's
    return n


def changes_in_a_row(c: sqlite3.Connection, pid: str, tid: str) -> int:
    """The "changes" verdicts on this task since the count was last set to zero: by an approve, by the lead's retry,
    by anything a person did to the task, or by a replan of its item, when that is the first replan of its proposal
    (a person approved the proposal; starting its replan again does not count). What moshpit does on its own does not.
    The reports of one reviewer run are one review."""
    item = c.execute("SELECT item_id FROM task WHERE project_id = ? AND id = ?", (pid, tid)).fetchone()["item_id"]
    first = {r[0] for r in c.execute("SELECT MIN(id) FROM audit_event WHERE project_id = ? AND action = ?"
                                     " GROUP BY object_id", (pid, replan.ACTION))}
    runs: set = set()
    for r in c.execute("SELECT id, action, actor_type, detail FROM audit_event WHERE project_id = ? AND"
                       " ((object_type = 'task' AND object_id = ?) OR action = ?) ORDER BY id DESC",
                       (pid, tid, replan.ACTION)):
        d = json.loads(r["detail"] or "{}")
        if r["action"] == "reported review":
            if d.get("verdict") != "changes":
                break
            runs.add(d.get("run") or r["id"])
        elif _by_a_person(r) or (r["action"] == "review retried" and r["actor_type"] == "agent"):
            break
        elif r["id"] in first and item in d.get("items", []):
            break
    return len(runs)
