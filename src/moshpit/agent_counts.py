"""What an agent is doing, in one place: the header, the home card and the runs list count and name agents with it.
The crew cards read the same agent row (ui/src/lib/avatar.tsx `stateOf`)."""

import sqlite3

KINDS = ("running", "waiting", "paused", "idle", "queued")


def kind(status: str, step: str | None) -> str | None:
    """The word for an agent row, or None for one that is done, stuck or failed."""
    if status == "starting" and step == "queued":
        return "queued"
    if status in ("starting", "running"):
        return "running"
    if status == "waiting":  # between turns the run waits for a message, not for an answer
        return "idle" if step == "idle" else "waiting"
    return "paused" if status in ("paused", "stopped") else None  # a stopped one shows as paused on its card


def count(conn: sqlite3.Connection, pid: str, stale: set[str]) -> dict[str, int]:
    """Agents of the project by kind. `stale` are the agents whose run has no process: they are in no run."""
    out = dict.fromkeys(KINDS, 0)
    rows = conn.execute("SELECT id, status, step FROM agent WHERE project_id = ? AND def_status != 'retired'", (pid,))
    for row in rows:
        found = kind(row["status"], row["step"])
        if found and row["id"] not in stale:
            out[found] += 1
    return out
