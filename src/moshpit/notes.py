"""The person's feedback notes. Only the person writes them, on moshpit's page: no agent tool reads or writes this table."""

import sqlite3

from moshpit import audit, db

MAX_TEXT = 2000
_SELECT = ("SELECT n.id, n.project_id, p.name AS project, n.text, n.page, n.author, n.created_at FROM feedback_note n"
           " JOIN project p ON p.id = n.project_id WHERE n.deleted_at IS NULL")


def add(conn: sqlite3.Connection, pid: str, text: str, page: str, author: str) -> dict:
    """Save a note. The audit keeps its length, not its words. The caller commits."""
    nid = db.new_uid()
    conn.execute("INSERT INTO feedback_note (id, project_id, text, page, author, created_at) VALUES (?,?,?,?,?,?)",
                 (nid, pid, text, page, author, db.now()))
    audit.record(conn, pid, "wrote note", "feedback_note", nid, {"chars": len(text)}, actor_id=author)
    return dict(conn.execute(f"{_SELECT} AND n.id = ?", (nid,)).fetchone())


def listed(conn: sqlite3.Connection) -> list[dict]:
    """The notes of all projects, newest first."""
    return [dict(r) for r in conn.execute(f"{_SELECT} ORDER BY n.rowid DESC")]
