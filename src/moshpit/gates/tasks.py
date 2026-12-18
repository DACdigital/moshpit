"""Task creation and state transitions (docs/spec/data-model.md, Task state machine)."""

import sqlite3

from moshpit import audit, db
from moshpit.gates.errors import GateError

STATUSES = ("backlog", "spec", "ready", "building", "review", "done", "stuck", "cancelled")
FINAL = ("done", "cancelled")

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


def check_new_task(conn: sqlite3.Connection, project_id: str, role: str | None, owns: list[str] | None) -> None:
    """Refuse an unknown role (422), or owns that overlap another open task (409 naming ids and paths)."""
    import json

    from moshpit.flow.plan import overlaps  # the same overlap rule the dispatcher uses; plan imports gates

    if role and not conn.execute("SELECT 1 FROM role WHERE project_id = ? AND id = ?", (project_id, role)).fetchone():
        raise GateError(422, "UNKNOWN_ROLE", f"role '{role}' does not exist")
    if not owns:
        return
    clashes = []
    for r in conn.execute("SELECT id, owns FROM task WHERE project_id = ? AND status NOT IN ('done', 'cancelled')"
                          " ORDER BY rowid", (project_id,)):
        both = overlaps(owns, json.loads(r["owns"] or "[]"))
        if both:
            clashes.append((r["id"], both))
    if clashes:
        raise GateError(409, "TASK_OWNS_OVERLAP",
                        "owns overlap with open tasks: " + "; ".join(f"{t} ({', '.join(p)})" for t, p in clashes),
                        [f"{t}: {', '.join(p)}" for t, p in clashes])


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
