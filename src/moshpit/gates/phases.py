"""Phase exit: the phase gate approval moves the project to the next phase."""

import sqlite3

from moshpit import audit, db
from moshpit.gates.errors import GateError


def round_in_design(conn: sqlite3.Connection, pid: str) -> int | None:
    """The number of the open milestone round that is in `design` and has its design version; None otherwise. The
    project stays in Build while it is."""
    row = conn.execute(
        "SELECT r.number FROM milestone_round r JOIN project p ON p.id = r.project_id JOIN audit_event e ON"
        " e.project_id = r.project_id AND e.action = 'started design version' AND json_extract(e.detail, '$.round')"
        " = r.number WHERE r.project_id = ? AND r.status = 'design' AND p.current_phase = 'build' LIMIT 1",
        (pid,)).fetchone()
    return row[0] if row else None


def prepare_exit(conn: sqlite3.Connection, project_id: str, payload: dict) -> str:
    """Check that the phase can raise its exit gate and return its id (payload.phase_id or current). In a round, Design
    raises its gate for the latest version although the phase is done."""
    phase_id = payload.get("phase_id") or conn.execute(
        "SELECT current_phase FROM project WHERE id = ?", (project_id,)).fetchone()[0]
    ph = conn.execute("SELECT * FROM phase WHERE project_id = ? AND id = ?", (project_id, phase_id)).fetchone()
    if not ph:
        raise GateError(422, "UNKNOWN_PHASE", f"phase '{phase_id}' does not exist")
    if ph["exit_gate"] != "phase":
        raise GateError(422, "PHASE_NO_GATE", f"phase '{phase_id}' has no exit gate")
    payload.pop("milestone_design", None)  # only moshpit says that a gate is a round's
    if phase_id == "design" and (number := round_in_design(conn, project_id)) and payload.get("version") == conn.execute(
            "SELECT MAX(version) FROM design_version WHERE project_id = ?", (project_id,)).fetchone()[0]:
        if conn.execute("SELECT 1 FROM approval WHERE project_id = ? AND gate = 'phase' AND status = 'open' AND"
                        " json_extract(payload, '$.milestone_design') = ?", (project_id, number)).fetchone():
            raise GateError(409, "PHASE_NOT_ACTIVE", "the design of this milestone is already waiting for approval")
        payload["milestone_design"] = number
        return phase_id
    if ph["status"] not in ("active", "reopened"):
        raise GateError(409, "PHASE_NOT_ACTIVE", f"phase '{phase_id}' is {ph['status']}, not active")
    return phase_id


def mark_at_gate(conn, project_id: str, phase_id: str, approval_id: str) -> None:
    conn.execute("UPDATE phase SET status = 'at_gate', exit_approval_id = ? WHERE project_id = ? AND id = ?",
                 (approval_id, project_id, phase_id))


def _phase_of(conn, approval: dict):
    return conn.execute("SELECT * FROM phase WHERE project_id = ? AND exit_approval_id = ?",
                        (approval["project_id"], approval["id"])).fetchone()


def _accept(conn, pid: str, version: int) -> None:
    conn.execute("UPDATE design_version SET accepted = 0 WHERE project_id = ?", (pid,))
    conn.execute("UPDATE design_version SET accepted = 1 WHERE project_id = ? AND version = ?", (pid, version))


def _round_design_approved(conn, approval: dict, number: int, actor_type: str, actor_id: str) -> None:
    """The design of a round: the version is the accepted one and the round goes on to the plan. No phase moves."""
    pid, version = approval["project_id"], approval["payload"]["version"]
    # planner_run is set here only after a reversed approval: that planner was stopped, a new one is due
    if not conn.execute("UPDATE milestone_round SET status = 'plan', planner_run = NULL, updated_at = ? WHERE"
                        " project_id = ? AND number = ? AND status = 'design'", (db.now(), pid, number)).rowcount:
        return
    _accept(conn, pid, version)
    audit.record(conn, pid, "approved milestone design", "design", f"v{version}",
                 {"round": number, "approval": approval["id"]}, actor_type=actor_type, actor_id=actor_id)


def on_approved(conn, approval: dict, actor_type: str, actor_id: str) -> None:
    pid = approval["project_id"]
    ph = _phase_of(conn, approval)
    if number := approval["payload"].get("milestone_design"):
        _round_design_approved(conn, approval, number, actor_type, actor_id)
    if not ph or ph["status"] != "at_gate":
        return
    ts = db.now()
    conn.execute("UPDATE phase SET status = 'done', ended_at = ? WHERE project_id = ? AND id = ?",
                 (ts, pid, ph["id"]))
    nxt = conn.execute("SELECT * FROM phase WHERE project_id = ? AND position > ? ORDER BY position LIMIT 1",
                       (pid, ph["position"])).fetchone()
    if nxt:
        conn.execute("UPDATE phase SET status = 'active', started_at = COALESCE(started_at, ?), ended_at = NULL"
                     " WHERE project_id = ? AND id = ?", (ts, pid, nxt["id"]))
        conn.execute("UPDATE project SET current_phase = ? WHERE id = ?", (nxt["id"], pid))
    version = approval["payload"].get("version")
    if ph["id"] == "design" and version:  # the approved design version is the accepted one
        _accept(conn, pid, version)
    audit.record(conn, pid, "advanced phase", "phase", ph["id"],
                 {"next": nxt["id"] if nxt else None, "approval": approval["id"]},
                 actor_type=actor_type, actor_id=actor_id)


def on_rejected(conn, approval: dict, actor_type: str, actor_id: str) -> None:
    """Rejected or expired exit gate: the phase goes back to active for more work."""
    ph = _phase_of(conn, approval)
    if ph and ph["status"] == "at_gate":
        conn.execute("UPDATE phase SET status = 'active' WHERE project_id = ? AND id = ?",
                     (approval["project_id"], ph["id"]))
        audit.record(conn, approval["project_id"], "phase back to active", "phase", ph["id"],
                     {"approval": approval["id"]}, actor_type=actor_type, actor_id=actor_id)


def on_reversed(conn, approval: dict, actor_type: str, actor_id: str) -> None:
    """A human reverses an approved exit: the phase is reopened and later phases wait again. The design of a round that
    is not planned yet goes back to `design`."""
    pid = approval["project_id"]
    if number := approval["payload"].get("milestone_design"):
        conn.execute("UPDATE milestone_round SET status = 'design', updated_at = ? WHERE project_id = ? AND"
                     " number = ? AND status = 'plan'", (db.now(), pid, number))
        return
    ph = _phase_of(conn, approval)
    if not ph or ph["status"] != "done":
        return
    conn.execute("UPDATE phase SET status = 'reopened', ended_at = NULL WHERE project_id = ? AND id = ?",
                 (pid, ph["id"]))
    conn.execute("UPDATE phase SET status = 'pending', started_at = NULL WHERE project_id = ?"
                 " AND position > ? AND status = 'active'", (pid, ph["position"]))
    conn.execute("UPDATE project SET current_phase = ? WHERE id = ?", (ph["id"], pid))
    audit.record(conn, pid, "reopened phase", "phase", ph["id"], {"approval": approval["id"]},
                 actor_type=actor_type, actor_id=actor_id)
