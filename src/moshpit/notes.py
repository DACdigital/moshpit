"""The person's feedback notes, and what they typed in "Plan more work". Only the person writes them, on moshpit's page:
no agent tool writes this table. A note taken into a plan is the person's own request: the planner and the lead read it."""

import sqlite3

from moshpit import audit, db
from moshpit.gates.errors import GateError

MAX_TEXT = 2000
MAX_PLAN = 8000  # what one planner start takes: the typed text and the ticked notes together
WINS = ("A request of the person counts as their decision where it plainly asks for the change. It wins over an older "
        "answer that the lead agent gave alone, also one that says out of scope. Ask the person only when the request is unclear.")
_REQUEST = "project_id = ? AND taken_at IS NOT NULL AND deleted_at IS NULL"
_SELECT = ("SELECT n.id, n.project_id, p.name AS project, n.text, n.page, n.author, n.created_at, n.taken_at FROM feedback_note n"
           " JOIN project p ON p.id = n.project_id WHERE n.deleted_at IS NULL")


def add(conn: sqlite3.Connection, pid: str, text: str, page: str, author: str, nid: str | None = None) -> dict:
    """Save a note. The audit keeps its length, not its words. The caller commits."""
    nid = nid or db.new_uid()
    conn.execute("INSERT INTO feedback_note (id, project_id, text, page, author, created_at) VALUES (?,?,?,?,?,?)",
                 (nid, pid, text, page, author, db.now()))
    audit.record(conn, pid, "wrote note", "feedback_note", nid, {"chars": len(text)}, actor_id=author)
    return dict(conn.execute(f"{_SELECT} AND n.id = ?", (nid,)).fetchone())


def listed(conn: sqlite3.Connection) -> list[dict]:
    """The notes of all projects, newest first."""
    return [dict(r) for r in conn.execute(f"{_SELECT} ORDER BY n.rowid DESC")]


def planning_text(conn: sqlite3.Connection, pid: str, ids: list[str], typed: str) -> str:
    """The typed text and the words of the ticked notes. Errors: NOTE_NOT_OPEN, NOTES_TOO_LONG."""
    lines, words = [], len(typed.strip())
    for nid in ids:
        row = conn.execute("SELECT text FROM feedback_note WHERE id = ? AND project_id = ? AND taken_at IS NULL"
                           " AND deleted_at IS NULL", (nid, pid)).fetchone()
        if not row:
            raise GateError(409, "NOTE_NOT_OPEN", "a ticked note is not open any more: look at the list and tick again")
        words += len(row["text"])
        lines.append(f"- note {nid}: " + "\n  ".join(row["text"].splitlines()))
    if words > MAX_PLAN:
        raise GateError(422, "NOTES_TOO_LONG", "that is too much for one plan: tick fewer notes or write less")
    return "\n\n".join(part for part in (typed.strip(), "The person's notes:\n" + "\n".join(lines)) if part)


def source_line(typed_id: str | None) -> str:
    """What the planner is told about the words it got from the person. `typed_id`: the note that holds the typed text."""
    own = f" The typed text is note {typed_id}." if typed_id else ""
    example = typed_id or "<id>"
    return (f"These are the person's own words.{own} In each spec you write for them, name the note that asks for it, as "
            f"\"Source: note {example}\". {WINS}")


def requests(conn: sqlite3.Connection, pid: str) -> list[dict]:
    """What the person asked for: the notes taken into a plan, the newest first."""
    return [dict(r) for r in conn.execute(
        f"SELECT id, text, taken_at FROM feedback_note WHERE {_REQUEST} ORDER BY taken_at DESC, rowid DESC", (pid,))]


def is_request(conn: sqlite3.Connection, pid: str, nid: str) -> bool:
    return conn.execute(f"SELECT 1 FROM feedback_note WHERE {_REQUEST} AND id = ?", (pid, nid)).fetchone() is not None


def take(conn: sqlite3.Connection, pid: str, ids: list[str], run_id: str, actor: str) -> None:
    """Mark the notes as given to this planner run. The caller commits."""
    for nid in ids:
        conn.execute("UPDATE feedback_note SET taken_at = ?, taken_run = ? WHERE id = ?", (db.now(), run_id, nid))
        audit.record(conn, pid, "took note into planning", "feedback_note", nid, {"run": run_id}, actor_id=actor)


def _change(conn: sqlite3.Connection, nid: str, change: str, only: str, args: tuple, action: str, actor: str) -> None:
    row = conn.execute(f"UPDATE feedback_note SET {change} WHERE id = ? AND deleted_at IS NULL AND {only}"
                       " RETURNING project_id", (*args, nid)).fetchone()
    if not row:
        raise GateError(409, "NOTE_CHANGED", "the note is not there any more, or it changed: look at the list again")
    audit.record(conn, row["project_id"], action, "feedback_note", nid, actor_id=actor)


def delete(conn: sqlite3.Connection, nid: str, actor: str) -> None:
    """Delete an open note. The row is kept. The caller commits."""
    _change(conn, nid, "deleted_at = ?", "taken_at IS NULL", (db.now(),), "deleted note", actor)


def put_back(conn: sqlite3.Connection, nid: str, actor: str) -> None:
    """Make a taken note open again. The caller commits."""
    _change(conn, nid, "taken_at = NULL, taken_run = NULL", "taken_at IS NOT NULL", (), "put note back", actor)
