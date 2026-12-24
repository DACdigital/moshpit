"""The seat a project runs on: one project, one owner, no pooling.

The owner is the accepted `seat_owner` setting (a user id, see commands.py). None accepted: the first user, else the
default seat. Every agent of the project must run on that seat. A `seat_owner` in .moshpit/project.yaml is only an
offer: while none is accepted and it is not the seat that would be used, the agents without a seat of their own wait
(`waits`), so that no other person's account pays for them."""

import json
import sqlite3

from moshpit import commands, models

DEFAULT = "default"


def _name(conn: sqlite3.Connection, uid: str) -> str:
    row = conn.execute("SELECT name FROM user WHERE id = ?", (uid,)).fetchone()
    return row[0] if row else uid


def first_user(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT id FROM user ORDER BY created_at, rowid LIMIT 1").fetchone()
    return row[0] if row else DEFAULT


def owner(conn: sqlite3.Connection, project_id: str) -> dict:
    """{id, name} of the seat owner of the project."""
    uid = commands.setting(conn, project_id, "seat_owner") or first_user(conn)
    return {"id": uid, "name": _name(conn, str(uid))}


def waiting(conn: sqlite3.Connection, project_id: str) -> str | None:
    """Why the project has no seat yet, in words for the operator: the repository names an owner that nobody accepted.
    None when it names the seat that is used anyway."""
    why = commands.waiting(conn, project_id, "seat_owner")
    offered = [p["value"] for p in commands.pending(conn, project_id) if p["name"] == "seat_owner"]
    return None if offered == [first_user(conn)] else why


def waits(conn: sqlite3.Connection, project_id: str, agent_id: str) -> str | None:
    """`waiting` for this agent. One with a seat of its own, or on a local model, goes on."""
    a = conn.execute("SELECT a.seat_user_id, a.setup, r.model FROM agent a JOIN role r ON r.project_id = a.project_id"
                     " AND r.id = a.role_id WHERE a.project_id = ? AND a.id = ?", (project_id, agent_id)).fetchone()
    if a is None or a[0] or models.parse(json.loads(a[1] or "{}").get("model") or a[2]):
        return None
    return waiting(conn, project_id)


def holds(conn: sqlite3.Connection, project_id: str) -> str | None:
    """`waiting`, when at least one active agent waits for it."""
    agents = conn.execute("SELECT id FROM agent WHERE project_id = ? AND def_status = 'active'", (project_id,)).fetchall()
    return next((why for a in agents if (why := waits(conn, project_id, a[0]))), None)


def key(conn: sqlite3.Connection, project_id: str, seat_user_id: str | None) -> str:
    """The seat key of an agent: its own seat, else the project owner's. Used by the queue, the meter and the
    dispatcher so they all look at the same seat."""
    return seat_user_id or owner(conn, project_id)["id"]


def mismatch(conn: sqlite3.Connection, project_id: str, agent_id: str) -> str | None:
    """The refusal text when the agent's seat is not the project owner's seat, else None. An agent with no
    seat of its own uses the owner's seat. While the owner waits for the operator there is nothing to compare with."""
    a = conn.execute("SELECT seat_user_id FROM agent WHERE project_id = ? AND id = ?",
                     (project_id, agent_id)).fetchone()
    if a is None or waiting(conn, project_id):
        return None
    own = owner(conn, project_id)
    seat = a[0] or own["id"]
    if seat == own["id"]:
        return None
    return (f"project '{project_id}' runs on the seat of {own['name']}, but agent {agent_id} is set to the seat of "
            f"{_name(conn, seat)}. Set the agent to the project owner's seat or change seat_owner.")
