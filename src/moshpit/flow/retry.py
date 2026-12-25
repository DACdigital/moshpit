"""Retry review: which stuck tasks may be sent through the review step again, and how often the lead may do it.

The cause of a stuck task is the `via` of the transition that made it stuck (the audit row moshpit wrote). Only a
task that the review step stuck is retried; a builder that gave up, a hand-made stuck and every other cause are not.
That list is one allow-list here, read by the service function and by the home card."""

import json
import sqlite3

from moshpit import stops
from moshpit.flow import replan

VIA = "review step"  # what review_step_failed writes on the transition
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


def lead_retries(c: sqlite3.Connection, pid: str, tid: str) -> int:
    """Retries by the lead on this task since the last audit row a person wrote about it."""
    since = c.execute("SELECT COALESCE(MAX(rowid), 0) FROM audit_event WHERE project_id = ? AND object_type = 'task'"
                      " AND object_id = ? AND actor_type = 'human'", (pid, tid)).fetchone()[0]
    return c.execute("SELECT COUNT(*) FROM audit_event WHERE project_id = ? AND object_type = 'task' AND object_id = ?"
                     " AND action = 'review retried' AND actor_type = 'agent' AND rowid > ?",
                     (pid, tid, since)).fetchone()[0]


def changes_in_a_row(c: sqlite3.Connection, pid: str, tid: str) -> int:
    """The "changes" verdicts on this task since the count was last set to zero: by an approve, by the lead's retry,
    by anything a person did to the task, or by a replan of its item. What moshpit does on its own does not."""
    item = c.execute("SELECT item_id FROM task WHERE project_id = ? AND id = ?", (pid, tid)).fetchone()["item_id"]
    n = 0
    for r in c.execute("SELECT action, actor_type, detail FROM audit_event WHERE project_id = ? AND"
                       " ((object_type = 'task' AND object_id = ?) OR action = ?) ORDER BY id DESC",
                       (pid, tid, replan.ACTION)):
        d = json.loads(r["detail"] or "{}")
        if r["action"] == "reported review":
            if d.get("verdict") != "changes":
                break
            n += 1
        elif r["actor_type"] == "human" or (r["action"] == "review retried" and r["actor_type"] == "agent"):
            break
        elif r["action"] == replan.ACTION and item in d.get("items", []):
            break
    return n
