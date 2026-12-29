"""Read the records of an ended run, split its time (run_time.split) and store the segments."""

import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime

from moshpit import commands, run_time


def _commands(conn: sqlite3.Connection, pid: str) -> list[list[str]]:
    """The project's accepted commands that test or check."""
    return [c["argv"] for c in commands.accepted(conn, pid)
            if c["argv"] and (c["name"] in ("test", "acceptance") or c["name"].startswith("eval:"))]


def waits(conn: sqlite3.Connection, pid: str, where: str, value: str) -> list[run_time.Wait]:
    """One wait for each approval of a run or task (`where`: a fixed condition with one value) that someone has to
    decide; a gate decided automatically is none. An escalated one was the lead's until the escalation."""
    out = []
    for a in conn.execute("SELECT id, mode, request_id, created_at, decided_at FROM approval"
                          f" WHERE project_id = ? AND {where} AND mode != 'auto'", (pid, value)).fetchall():
        who = "wait_person" if a["mode"] == "human" else "wait_agent"
        since, blocking = a["created_at"], a["request_id"] is not None
        up = conn.execute("SELECT MIN(ts) AS ts FROM audit_event WHERE project_id = ? AND object_type = 'approval'"
                          " AND object_id = ? AND action = 'escalated approval'", (pid, a["id"])).fetchone()["ts"]
        if up:
            out.append(run_time.Wait(since, up, "wait_agent", blocking))
            since = up
        out.append(run_time.Wait(since, a["decided_at"], who, blocking))
    return out


def pauses(conn: sqlite3.Connection, pid: str) -> list[tuple[str, str | None]]:
    out: list[tuple[str, str | None]] = []
    since = None
    for r in conn.execute("SELECT ts, action FROM audit_event WHERE project_id = ? AND action IN"
                          " ('paused dispatch','resumed dispatch') ORDER BY id", (pid,)):
        if r["action"] == "paused dispatch":
            since = since or r["ts"]
        elif since:
            out.append((since, r["ts"]))
            since = None
    return out + ([(since, None)] if since else [])


def compute(conn: sqlite3.Connection, pid: str, run_id: str) -> list[tuple[int, int, str]] | None:
    """The segments of an ended run from its records; None for a running or unknown run. Writes nothing."""
    run = conn.execute("SELECT started_at, ended_at, exit_reason FROM run WHERE project_id = ? AND id = ?"
                       " AND status != 'running' AND ended_at IS NOT NULL", (pid, run_id)).fetchone()
    if not run:
        return None
    events = [(r["ts"], r["kind"], json.loads(r["payload"])) for r in conn.execute(
        "SELECT ts, kind, payload FROM run_event WHERE project_id = ? AND run_id = ? ORDER BY seq", (pid, run_id))]
    return run_time.split(
        run["started_at"], run["ended_at"], events, waits(conn, pid, "run_id = ?", run_id), pauses(conn, pid),
        project_commands=_commands(conn, pid),
        cut_by_restart=run["exit_reason"] == "interrupted",  # only the next start of the server writes this reason
        gaps=[(g["started"], g["ended"]) for g in conn.execute("SELECT started, ended FROM server_gap")])


def store(conn: sqlite3.Connection, pid: str, run_id: str) -> None:
    """(Re)write the segments of an ended run and commit. A running or unknown run is left alone."""
    segments = compute(conn, pid, run_id)
    if segments is None:
        return
    conn.execute("DELETE FROM run_time WHERE project_id = ? AND run_id = ?", (pid, run_id))
    conn.executemany("INSERT INTO run_time (project_id, run_id, started, ended, kind) VALUES (?,?,?,?,?)",
                     [(pid, run_id, *s) for s in segments])
    conn.commit()


def record_gap(conn: sqlite3.Connection, since: float, until: float) -> None:
    """Keep that the server did not run from `since` to `until`, and split again the runs that ended after it began:
    one of them may have been stored before the gap was seen. The bounds are two checks of the watch, so up to one
    tick of time in which the server ran goes with the gap."""
    since_at, until_at = (datetime.fromtimestamp(t, UTC).isoformat() for t in (since, until))
    conn.execute("INSERT INTO server_gap (started, ended) VALUES (?,?)", (since_at, until_at))
    conn.commit()
    for r in conn.execute("SELECT DISTINCT project_id, run_id FROM run_time WHERE ended > ?", (int(since),)).fetchall():
        store(conn, r["project_id"], r["run_id"])


def unstored(conn: sqlite3.Connection, pid: str) -> list[str]:
    """The ended runs that have no segments: runs from before this feature, and runs that ended without a driver (a
    failed start, a restart)."""
    return [r["id"] for r in conn.execute(
        "SELECT id FROM run WHERE project_id = ? AND status != 'running' AND ended_at IS NOT NULL AND NOT EXISTS"
        " (SELECT 1 FROM run_time t WHERE t.project_id = run.project_id AND t.run_id = run.id)", (pid,)).fetchall()]


def fill_missing(conn: sqlite3.Connection, pid: str, stop: Callable[[], bool] = lambda: False) -> None:
    """Store the segments of the runs that have none. It writes: not for a page read. `stop` is asked before each
    run; the runs left out stay for a later call."""
    for run_id in unstored(conn, pid):
        if stop():
            return
        store(conn, pid, run_id)
