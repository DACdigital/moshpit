"""The standing chat between the person and the lead. A message is saved before anything is done with it, and it is
not tied to a run, so it can be written when no agent runs and is still there after a restart."""

import sqlite3

from moshpit import audit, db

MAX_TEXT = 20_000
PAGE_LIMIT = 200
_COLUMNS = "id, who, text, created_at AS at, reply_to, state"


def add(conn: sqlite3.Connection, pid: str, who: str, text: str, reply_to: str | None = None) -> dict:
    """Save a message of the `person` or of the `lead`. Only a person's message has a delivery state.
    The caller commits."""
    mid = db.new_uid()
    conn.execute("INSERT INTO chat_message (id, project_id, who, text, created_at, reply_to, state) VALUES (?,?,?,?,?,?,?)",
                 (mid, pid, who, text, db.now(), reply_to, "saved" if who == "person" else None))
    return dict(conn.execute(f"SELECT {_COLUMNS} FROM chat_message WHERE id = ?", (mid,)).fetchone())


def send(conn: sqlite3.Connection, pid: str, text: str, actor_id: str) -> dict:
    """A message the person wrote on moshpit's page. The audit keeps its length, not its words. The caller commits."""
    message = add(conn, pid, "person", text)
    audit.record(conn, pid, "sent chat message", "chat_message", message["id"], {"chars": len(text)}, actor_id=actor_id)
    return message


def newest(conn: sqlite3.Connection, pid: str, limit: int = PAGE_LIMIT) -> list[dict]:
    """The newest `limit` messages, oldest first."""
    rows = conn.execute(f"SELECT {_COLUMNS} FROM chat_message WHERE project_id = ? ORDER BY rowid DESC LIMIT ?",
                        (pid, limit)).fetchall()
    return [dict(r) for r in reversed(rows)]


def older_from_person(conn: sqlite3.Connection, pid: str, shown: list[dict]) -> int:
    """How many messages of the person are not among `shown`."""
    total = conn.execute("SELECT COUNT(*) FROM chat_message WHERE project_id = ? AND who = 'person'", (pid,)).fetchone()[0]
    return total - sum(m["who"] == "person" for m in shown)
