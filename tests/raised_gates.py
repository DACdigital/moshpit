"""Open a gate the way moshpit's own code does (the API has no route that raises one), and store what it needs."""

import contextlib
from typing import Any

from moshpit import audit, db
from moshpit.gates import approvals


def open_gate(app: Any, gate: str, title: str, pid: str = "demo", **kw: Any) -> dict:
    """The new approval, shaped as GET returns it. A gate denied by a rule fails the test."""
    with contextlib.closing(db.connect(app.state.db_path)) as conn:
        res = approvals.raise_gate(conn, app.state.bus, pid, gate, title, **kw)
    assert res.approval is not None, res.decision
    return res.approval


def approve_review(f: Any, tid: str) -> None:
    """The latest review of the task approved the commit its branch is at, without running a reviewer."""
    commit = f.git("rev-parse", f"refs/heads/task/{tid}").strip()
    run = f"reviewed-{commit[:8]}"
    with contextlib.closing(db.connect(f.c.app.state.db_path)) as conn:
        audit.record(conn, "demo", "started review", "task", tid, {"run": run, "commit": commit}, actor_type="moshpit")
        conn.execute("INSERT INTO review (project_id, uid, task_id, run_id, verdict, summary, findings, created_at)"
                     " VALUES ('demo', ?, ?, ?, 'approve', 'ok', '[]', ?)", (db.new_uid(), tid, run, db.now()))
        audit.record(conn, "demo", "reported review", "task", tid, {"run": run, "verdict": "approve"}, actor_type="agent")
        conn.commit()
