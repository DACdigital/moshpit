"""Shared test helper: put a task in `backlog` in the project's current phase, the way the API does it.

Moved out of src/moshpit/gates/tasks.py: only tests called it (the API route inserts its own task), so it lives with
the tests now."""

import sqlite3

from moshpit import db


def create_task(conn: sqlite3.Connection, project_id: str, title: str, *, actor_id: str,
                phase_id: str | None = None) -> str:
    """A task in `backlog` in the current phase."""
    phase = phase_id or conn.execute("SELECT current_phase FROM project WHERE id = ?",
                                     (project_id,)).fetchone()[0]
    tid = f"T-{db.next_id(conn, project_id, 'task')}"
    conn.execute(
        "INSERT INTO task (project_id, id, uid, phase_id, title, branch, created_by, created_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (project_id, tid, db.new_uid(), phase, title, f"task/{tid}", actor_id, db.now()))
    conn.commit()
    return tid