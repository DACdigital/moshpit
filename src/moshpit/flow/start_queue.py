"""The start queue: agent starts the run manager refused as busy, kept in the database.

One row per (project, task, kind). A scenario start has an item, not a task: its key is `item:<id>`.
The rows are only data. FlowService tries them again (see `drain_start_queue`): when a run ends, at server start,
when an agent is added, and right after a start was queued while nothing is live. There is no timer.
"""

import json

from moshpit import db, stops

KINDS = ("builder_restart", "review", "scenarios")
MAX_FAILURES = 3  # errors that are not "busy" before the start is given up
BUSY_CODES = ("TASK_BUSY", "TASK_CHANGED", "AGENT_BUSY", "NO_AGENT", stops.HELD)  # a stopped start is dropped, not queued


def item_key(item: str) -> str:
    return f"item:{item}"


def enqueue(c, pid: str, key: str, kind: str, role: str, payload: dict | None = None) -> None:
    """Queue a start, or replace the payload of the one already queued for the same (project, task, kind).
    The failure count of a queued start is kept. No commit."""
    if kind not in KINDS:
        raise ValueError(f"unknown start kind {kind!r}")
    c.execute("INSERT INTO start_queue (project_id, task_id, kind, role, payload, queued_at) VALUES (?,?,?,?,?,?)"
              " ON CONFLICT(project_id, task_id, kind) DO UPDATE SET payload = excluded.payload, role = excluded.role",
              (pid, key, kind, role, db.dumps(payload or {}), db.now()))


def pending(c, pid: str | None = None) -> list[dict]:
    """Queued starts, oldest first, with the payload decoded."""
    sql, args = "SELECT * FROM start_queue", []
    if pid is not None:
        sql, args = sql + " WHERE project_id = ?", [pid]
    out = []
    for r in c.execute(sql + " ORDER BY queued_at, rowid", args):
        row = dict(r)
        row["payload_raw"] = row["payload"]  # what remove() compares, so a row queued again meanwhile is kept
        try:
            row["payload"] = json.loads(row["payload"])
        except ValueError:
            row["payload"] = {}
        out.append(row)
    return out


def is_queued(c, pid: str, key: str, kind: str) -> bool:
    return c.execute("SELECT 1 FROM start_queue WHERE project_id = ? AND task_id = ? AND kind = ?",
                     (pid, key, kind)).fetchone() is not None


def remove(c, row: dict) -> None:
    """Delete the row as it was read. A row queued again meanwhile (a newer payload) stays for the next drain."""
    c.execute("DELETE FROM start_queue WHERE project_id = ? AND task_id = ? AND kind = ? AND payload = ?",
              (row["project_id"], row["task_id"], row["kind"], row["payload_raw"]))


def fail(c, row: dict, why: str) -> int:
    """Count one failure that is not a busy refusal; returns the new count."""
    c.execute("UPDATE start_queue SET failures = failures + 1, last_error = ? WHERE project_id = ? AND task_id = ?"
              " AND kind = ?", (why[:300], row["project_id"], row["task_id"], row["kind"]))
    return row["failures"] + 1
