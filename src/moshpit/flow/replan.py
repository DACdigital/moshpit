"""Which replan is running, read from the database: no state in memory, so it ends when the planner run ends and a
restart does not lose it.

A replan is "running" while the planner run that `moshpit_replan` started is queued or running, and its proposal is
approved and not yet applied. The run is recorded in the audit log (`replan run`) once it has started; a replan
whose planner could not start leaves no such row and blocks nothing."""

import json
import re
import sqlite3
from datetime import UTC, datetime

from moshpit.flow import advisor

START_LIMIT_S = 300  # a `started replan` row counts as live for 5 minutes: a start that dies silently must not block for good

STARTED = "started replan"
ACTION = "replan run"
NOT_STARTED = "replan not started"
LOOKBACK = 20  # the newest replan rows; older ones are long over


def named_items(conn: sqlite3.Connection, pid: str, note: str) -> list[str]:
    """The roadmap items the lead's note names. A note that names none leaves every item open to change."""
    ids = [r["id"] for r in conn.execute("SELECT id FROM roadmap_item WHERE project_id = ? ORDER BY rowid", (pid,))]
    hit = [i for i in ids if re.search(rf"(?<![\w-]){re.escape(i)}(?![\w-])", note or "")]
    return hit or ids


def running(conn: sqlite3.Connection, pid: str, queued: set[str] | frozenset[str] = frozenset()) -> dict | None:
    """{"proposal", "run_id", "agent_id", "items"} of the replan that is running now, or None.
    `queued` holds the ids of planner runs that wait for a seat (they have no run row yet)."""
    rows = conn.execute("SELECT object_id, detail FROM audit_event WHERE project_id = ? AND action = ?"
                        " ORDER BY id DESC LIMIT ?", (pid, ACTION, LOOKBACK)).fetchall()
    for r in rows:
        aid, d = r["object_id"], json.loads(r["detail"] or "{}")
        appr = conn.execute("SELECT status FROM approval WHERE project_id = ? AND id = ?", (pid, aid)).fetchone()
        if not appr or appr["status"] != "approved" or advisor.applied(conn, pid, aid):
            continue
        run = conn.execute("SELECT status FROM run WHERE project_id = ? AND id = ?", (pid, d.get("run_id"))).fetchone()
        if (run["status"] == "running") if run else d.get("run_id") in queued:
            return {"proposal": aid, "run_id": d.get("run_id"), "agent_id": d.get("agent_id"),
                    "items": d.get("items") or []}
    return None


def starting(conn: sqlite3.Connection, pid: str, agent_id: str) -> str | None:
    """The proposal id of a replan whose planner `agent_id` is being started: the lead began it and no `replan run` or
    `replan not started` row follows. The planner may call a tool before moshpit has written its run row.
    The window is for the planner named in the `started replan` row, and lasts START_LIMIT_S at most."""
    rows = conn.execute("SELECT id, action, object_id, detail, ts FROM audit_event WHERE project_id = ?"
                        " AND action IN (?,?,?) ORDER BY id DESC LIMIT ?",
                        (pid, STARTED, ACTION, NOT_STARTED, LOOKBACK)).fetchall()
    closed: set[str] = set()
    for r in rows:
        if r["action"] != STARTED:
            closed.add(r["object_id"])
            continue
        aid = r["object_id"]
        if json.loads(r["detail"] or "{}").get("planner") != agent_id:  # no planner named: fail closed
            continue
        if (datetime.now(UTC) - datetime.fromisoformat(r["ts"])).total_seconds() > START_LIMIT_S:
            continue
        appr = conn.execute("SELECT status FROM approval WHERE project_id = ? AND id = ?", (pid, aid)).fetchone()
        if aid not in closed and appr and appr["status"] == "approved" and not advisor.applied(conn, pid, aid):
            return aid
    return None
