"""Task creation and state transitions (docs/spec/data-model.md, Task state machine)."""

import json
import sqlite3

from moshpit import audit, db
from moshpit.flow.paths import normalise_owns, normalise_stored
from moshpit.gates.errors import GateError

STATUSES = ("backlog", "spec", "ready", "building", "review", "done", "stuck", "cancelled")

ALLOWED: dict[str, set[str]] = {
    "backlog": {"spec"},
    "spec": {"ready"},
    "ready": {"building"},
    "building": {"review", "stuck"},
    "review": {"building", "done", "stuck"},
    "stuck": {"building", "ready"},
}
for _s in ALLOWED:
    ALLOWED[_s].add("cancelled")

# transition -> gate that must have an approved approval for the task
GATED = {("spec", "ready"): "spec", ("review", "done"): "merge"}


def get(conn: sqlite3.Connection, project_id: str, task_id: str) -> dict:
    row = conn.execute("SELECT * FROM task WHERE project_id = ? AND id = ?", (project_id, task_id)).fetchone()
    if not row:
        raise GateError(404, "TASK_NOT_FOUND", f"task '{task_id}' not found")
    return dict(row)


def clean_owns(owns: list[str]) -> list[str]:
    """Normalise a caller's owns or raise 422 INVALID_OWNS. Cheap and lock-free: call it before the write lock."""
    try:
        return normalise_owns(owns)
    except ValueError as e:
        raise GateError(422, "INVALID_OWNS", str(e))


def check_new_task(conn: sqlite3.Connection, project_id: str, role: str | None, owns: list[str] | None) -> list[str] | None:
    """Refuse an unusable role (422) or bad owns (422), or owns that overlap another open task (409).

    Returns the normalised owns. The caller holds the write lock (db.begin_write) from before this
    check until its insert is committed, so two callers cannot both pass.
    """
    from moshpit.flow.plan import NOT_BUILDERS, overlaps  # the dispatcher's rules; plan imports gates

    if role:
        row = conn.execute("SELECT status FROM role WHERE project_id = ? AND id = ?", (project_id, role)).fetchone()
        if not row:
            raise GateError(422, "UNKNOWN_ROLE", f"role '{role}' does not exist")
        if row["status"] != "active":
            raise GateError(422, "ROLE_NOT_USABLE", f"role '{role}' is {row['status']}, not active")
        if role in NOT_BUILDERS:
            raise GateError(422, "ROLE_NOT_USABLE", f"role '{role}' is not a builder role; a task needs one that builds")
    if owns is None:
        return None
    owns = clean_owns(owns)
    clashes = []
    for r in conn.execute("SELECT id, owns FROM task WHERE project_id = ? AND status NOT IN ('done', 'cancelled')"
                          " ORDER BY rowid", (project_id,)):
        theirs = normalise_stored(json.loads(r["owns"] or "[]"))
        mine = [x for x in owns if overlaps([x], theirs)]  # only the caller's own entries are echoed
        if mine:
            clashes.append((r["id"], mine))
    if clashes:
        raise GateError(409, "TASK_OWNS_OVERLAP",
                        "owns overlap with open tasks: " + "; ".join(f"{t} ({', '.join(p)})" for t, p in clashes),
                        [f"{t}: {', '.join(p)}" for t, p in clashes])
    return owns


def create_task(conn: sqlite3.Connection, project_id: str, title: str, *, actor_id: str,
                phase_id: str | None = None) -> str:
    """Small helper for callers without the API: a task in `backlog` in the current phase."""
    phase = phase_id or conn.execute("SELECT current_phase FROM project WHERE id = ?",
                                     (project_id,)).fetchone()[0]
    tid = f"T-{db.next_id(conn, project_id, 'task')}"
    conn.execute(
        "INSERT INTO task (project_id, id, uid, phase_id, title, branch, created_by, created_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (project_id, tid, db.new_uid(), phase, title, f"task/{tid}", actor_id, db.now()))
    conn.commit()
    return tid


def _has_approved(conn, project_id: str, task_id: str, gate: str) -> bool:
    row = conn.execute(
        "SELECT status FROM approval WHERE project_id = ? AND task_id = ? AND gate = ?"
        " ORDER BY rowid DESC LIMIT 1", (project_id, task_id, gate)).fetchone()
    return bool(row and row["status"] == "approved")


def apply_transition(conn, project_id: str, task_id: str, to: str, *, actor_type: str, actor_id: str,
                     note: str | None = None, via: str = "api") -> dict:
    """Validate and write one transition plus its audit event. No commit; returns the task."""
    t = get(conn, project_id, task_id)
    frm = t["status"]
    if to not in STATUSES:
        raise GateError(422, "UNKNOWN_STATUS", f"unknown task status '{to}'")
    if to not in ALLOWED.get(frm, set()):
        raise GateError(409, "BAD_TRANSITION", f"task {task_id} cannot go from {frm} to {to}")
    sets: dict = {"status": to}
    if to == "stuck":
        sets["status_before_stuck"] = frm
    elif frm == "stuck":
        sets["status_before_stuck"] = None
        if to == "ready":
            sets["agent_id"] = None  # reassigned
    cols = ", ".join(f"{k} = ?" for k in sets)
    conn.execute(f"UPDATE task SET {cols} WHERE project_id = ? AND id = ?",
                 (*sets.values(), project_id, task_id))
    if to in ("review", "done"):  # the builder's round is over: what it was sent back for is no longer asked
        conn.execute("DELETE FROM builder_note WHERE project_id = ? AND task_id = ?", (project_id, task_id))
    audit.record(conn, project_id, "changed task status", "task", task_id,
                 {"from": frm, "to": to, "note": note, "via": via}, actor_type=actor_type, actor_id=actor_id)
    return get(conn, project_id, task_id)


def transition(conn, bus, project_id: str, task_id: str, to: str, *, actor_id: str,
               actor_type: str = "human", note: str | None = None, via_gate: bool = False) -> dict:
    """Move a task. spec -> ready and review -> done need an approved gate unless via_gate is set."""
    t = get(conn, project_id, task_id)
    gate = GATED.get((t["status"], to))
    if gate and not via_gate and not _has_approved(conn, project_id, task_id, gate):
        raise GateError(409, "GATE_REQUIRED",
                        f"task {task_id} needs an approved {gate} gate for {t['status']} -> {to}")
    out = apply_transition(conn, project_id, task_id, to, actor_type=actor_type, actor_id=actor_id,
                           note=note, via="gate" if via_gate else "api")
    conn.commit()
    publish_task(bus, project_id, out)
    return out


def publish_task(bus, project_id: str, task: dict) -> None:
    if bus:
        bus.publish({"project_id": project_id, "run_id": None, "kind": "task", "task_id": task["id"],
                     "status": task["status"]})
