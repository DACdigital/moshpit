"""A person's stop: Kill the amps, or stopping the lead run. It holds until a person starts the lead again.

Stored in the database, so it survives a server restart. One row per stopped project and scope: 'project' (Kill the
amps) or 'lead' (the lead run was stopped). What is checked and what lifts it live here, and only here.
"""

import sqlite3
from datetime import datetime

from moshpit import db

PROJECT, LEAD = "project", "lead"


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


def message(at: str) -> str:
    return f"Stopped by you at {datetime.fromisoformat(at).astimezone():%H:%M}. The lead stays stopped until you start it. Other agents can still start; check Runs."
