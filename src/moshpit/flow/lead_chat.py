"""The standing chat between the person and the lead. A message is saved before anything is done with it, and it is
not tied to a run, so it can be written when no agent runs and is still there after a restart.

States of a message of the person: `saved` (no lead has it), `with_lead` (run_id has it), `answered`. `asks` counts
the turns of that run which ended with it and no answer: after 1 the lead is reminded, after ASKS it is left alone and
the page says so. A message goes to every new lead run until it is answered or left alone."""

import json
import sqlite3
from pathlib import Path

from moshpit import audit, db

MAX_TEXT = 20_000
PAGE_LIMIT = 200
ASKS = 2  # turns without an answer: one reminder, then the page says there is none
_COLUMNS = "id, who, text, created_at AS at, reply_to, state, run_id, asks, numbers"
OPEN = "project_id = ? AND who = 'person' AND state != 'answered' AND asks < ?"

def _message(row: sqlite3.Row) -> dict:
    out = dict(row)
    out["no_answer"] = out.pop("asks") >= ASKS and out["state"] != "answered"
    out["numbers"] = json.loads(out["numbers"]) if out["numbers"] else None
    return out


def add(conn: sqlite3.Connection, pid: str, who: str, text: str, reply_to: str | None = None,
        numbers: dict | None = None) -> dict:
    """Save a message of the `person` or of the `lead`. Only a person's message has a delivery state.
    The caller commits."""
    mid = db.new_uid()
    conn.execute("INSERT INTO chat_message (id, project_id, who, text, created_at, reply_to, state, numbers)"
                 " VALUES (?,?,?,?,?,?,?,?)", (mid, pid, who, text, db.now(), reply_to,
                                               "saved" if who == "person" else None,
                                               json.dumps(numbers) if numbers else None))
    return _message(conn.execute(f"SELECT {_COLUMNS} FROM chat_message WHERE id = ?", (mid,)).fetchone())


def send(conn: sqlite3.Connection, pid: str, text: str, actor_id: str) -> dict:
    """A message the person wrote on moshpit's page. The audit keeps its length, not its words. The caller commits."""
    message = add(conn, pid, "person", text)
    audit.record(conn, pid, "sent chat message", "chat_message", message["id"], {"chars": len(text)}, actor_id=actor_id)
    return message


def newest(conn: sqlite3.Connection, pid: str, limit: int = PAGE_LIMIT) -> list[dict]:
    """The newest `limit` messages, oldest first."""
    rows = conn.execute(f"SELECT {_COLUMNS} FROM chat_message WHERE project_id = ? ORDER BY rowid DESC LIMIT ?",
                        (pid, limit)).fetchall()
    return [_message(r) for r in reversed(rows)]


def older_from_person(conn: sqlite3.Connection, pid: str, shown: list[dict]) -> int:
    """How many messages of the person are not among `shown`."""
    total = conn.execute("SELECT COUNT(*) FROM chat_message WHERE project_id = ? AND who = 'person'", (pid,)).fetchone()[0]
    return total - sum(m["who"] == "person" for m in shown)


# the state the lead answers from --------------------------------------------------------------

def numbers(conn: sqlite3.Connection, data_dir: Path, pid: str) -> dict:
    """The state of the project from moshpit's own database: the lead gets it with a message, and the page shows it
    under the answer."""
    from moshpit.flow import roadmap_view  # lazy: it imports the routes, which import this module

    phases = roadmap_view.build(conn, data_dir, pid)["phases"]
    return {
        "phase": conn.execute("SELECT current_phase FROM project WHERE id = ?", (pid,)).fetchone()[0],
        "tasks": {r["status"]: r["n"] for r in conn.execute(
            "SELECT status, COUNT(*) AS n FROM task WHERE project_id = ? GROUP BY status", (pid,))},
        "scenarios": {"pass": sum(p["progress"]["scenarios_pass"] for p in phases),
                      "total": sum(p["progress"]["scenarios_total"] for p in phases)},
        "waiting_for_person": conn.execute("SELECT COUNT(*) FROM approval WHERE project_id = ? AND status = 'open'"
                                           " AND mode = 'human'", (pid,)).fetchone()[0],  # as the menu badge counts
        "stuck": [r[0] for r in conn.execute("SELECT id FROM task WHERE project_id = ? AND status = 'stuck'"
                                             " ORDER BY rowid", (pid,))],
    }


# turns of the lead ------------------------------------------------------------------------

def turn_ended(conn: sqlite3.Connection, pid: str, run_id: str, queued: set[str]) -> list[str]:
    """A turn of the lead ended: count it for each message the run has had and not answered. `queued`: the refs still
    waiting to go out. Returns the ids to remind the lead of. The caller commits."""
    rows = [r for r in conn.execute(f"SELECT id, asks FROM chat_message WHERE {OPEN} AND run_id = ? ORDER BY rowid",
                                    (pid, ASKS, run_id)) if f"chat/{r['id']}" not in queued]
    conn.executemany("UPDATE chat_message SET asks = asks + 1 WHERE id = ?", [(r["id"],) for r in rows])
    return [r["id"] for r in rows if r["asks"] + 1 < ASKS]


def run_ended(conn: sqlite3.Connection, pid: str, run_id: str) -> None:
    """What the run had and did not answer is with nobody now: saved again, for the next lead. The caller commits."""
    conn.execute(f"UPDATE chat_message SET state = 'saved', run_id = NULL WHERE {OPEN} AND run_id = ?", (pid, ASKS, run_id))


def waiting_projects(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT DISTINCT project_id FROM chat_message WHERE who = 'person'"
                                       " AND state != 'answered' AND asks < ?", (ASKS,))]


def answer(conn: sqlite3.Connection, data_dir: Path, pid: str, message_id: str, text: str) -> None:
    """The lead's answer to one message of the person. Raises ValueError with what is wrong. The caller commits."""
    if not text.strip():
        raise ValueError("the answer is empty")
    if len(text) > MAX_TEXT:
        raise ValueError(f"the answer is too long: at most {MAX_TEXT} characters")
    state = numbers(conn, data_dir, pid)
    db.begin_write(conn)
    row = conn.execute("SELECT state FROM chat_message WHERE id = ? AND project_id = ? AND who = 'person'",
                       (message_id, pid)).fetchone()
    if not row:
        raise ValueError(f"no chat message {message_id} of the person in this project")
    if row["state"] == "answered":
        raise ValueError(f"{message_id} is already answered")
    conn.execute("UPDATE chat_message SET state = 'answered' WHERE id = ?", (message_id,))
    add(conn, pid, "lead", text, reply_to=message_id, numbers=state)
