"""The seat a project runs on: one project, one owner, no pooling.

The owner is `seat_owner` (a user id) in .moshpit/project.yaml. Unset: the first user, else the default seat.
Every agent of the project must run on that seat."""

import sqlite3
from pathlib import Path

import yaml

from moshpit.safe_read import FileTooLarge, ReadError, read_text_safe

DEFAULT = "default"
MAX_BYTES = 1_000_000  # a bigger project.yaml is never read


class SeatConfigError(ValueError):
    """project.yaml is over the size cap. The text holds the bare file name only, no path."""


def _configured(repo_path: str, strict: bool = False) -> str | None:
    """`seat_owner` of the project. A project.yaml over MAX_BYTES is not read: unset, or with `strict` an error."""
    path = Path(repo_path) / ".moshpit" / "project.yaml"
    try:
        data = yaml.safe_load(read_text_safe(path, max_bytes=MAX_BYTES)) or {}
        value = data.get("seat_owner")
    except FileTooLarge:
        if strict:
            raise SeatConfigError(f"{path.name} is over {MAX_BYTES} bytes") from None
        return None
    except ReadError:
        return None
    except (OSError, ValueError, yaml.YAMLError, AttributeError):  # ValueError: not UTF-8
        return None
    return value.strip() if isinstance(value, str) and value.strip() else None


def _name(conn: sqlite3.Connection, uid: str) -> str:
    row = conn.execute("SELECT name FROM user WHERE id = ?", (uid,)).fetchone()
    return row[0] if row else uid


def first_user(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT id FROM user ORDER BY created_at, rowid LIMIT 1").fetchone()
    return row[0] if row else DEFAULT


def owner(conn: sqlite3.Connection, project_id: str, strict: bool = False) -> dict:
    """{id, name} of the seat owner of the project. Display and the restore read it leniently (an over-cap
    project.yaml is unset). The live paths pass `strict`: that case raises SeatConfigError, so it is not taken for
    "no seat_owner"."""
    row = conn.execute("SELECT repo_path FROM project WHERE id = ?", (project_id,)).fetchone()
    uid = (_configured(row[0], strict) if row else None) or first_user(conn)
    return {"id": uid, "name": _name(conn, uid)}


def key(conn: sqlite3.Connection, project_id: str, seat_user_id: str | None) -> str:
    """The seat key of an agent: its own seat, else the project owner's. Used by the queue, the meter and the
    dispatcher so they all look at the same seat."""
    return seat_user_id or owner(conn, project_id)["id"]


def mismatch(conn: sqlite3.Connection, project_id: str, agent_id: str) -> str | None:
    """The refusal text when the agent's seat is not the project owner's seat, else None. An agent with no
    seat of its own uses the owner's seat."""
    a = conn.execute("SELECT seat_user_id FROM agent WHERE project_id = ? AND id = ?",
                     (project_id, agent_id)).fetchone()
    if a is None:
        return None
    try:
        own = owner(conn, project_id, strict=True)
    except SeatConfigError as e:
        return str(e)  # the run is refused and the dispatcher waits, with this reason shown
    seat = a[0] or own["id"]
    if seat == own["id"]:
        return None
    return (f"project '{project_id}' runs on the seat of {own['name']}, but agent {agent_id} is set to the seat of "
            f"{_name(conn, seat)}. Set the agent to the project owner's seat or change seat_owner.")
