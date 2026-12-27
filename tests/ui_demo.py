"""Neutral demo data for the UI tests and screenshots: one project with tasks, approvals and a run."""

import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from moshpit import db
from moshpit.events import EventBus
from moshpit.gates import approvals
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests.task_helpers import create_task

DEMO_ID = "demo-shop"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   capture_output=True, text=True, check=True)


def seed_demo(db_path: Path, repo: Path) -> str:
    """Create the db, a git repo with the default template, and some work to look at. Returns the project id."""
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("demo\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    db.init_db(db_path)
    conn = db.connect(db_path)
    try:
        write_template(repo, "demo-shop", DEMO_ID)
        sync_project(conn, repo)
        bus = EventBus()
        for i, title in enumerate(["Checkout page with a long title that must wrap on a narrow phone screen",
                                   "Cart totals", "Product search", "Order confirmation email"]):
            tid = create_task(conn, DEMO_ID, title, actor_id="A-01")
            status = ["building", "review", "done", "backlog"][i]
            conn.execute("UPDATE task SET status=? WHERE project_id=? AND id=?", (status, DEMO_ID, tid))
        conn.commit()
        conn.execute("DELETE FROM gate_rule WHERE project_id = ?", (DEMO_ID,))
        conn.execute("UPDATE project SET autonomy='supervised', default_gate_mode='human' WHERE id=?", (DEMO_ID,))
        conn.commit()
        approvals.raise_gate(conn, bus, DEMO_ID, "spec", "Approve the spec for the checkout page",
                             agent_id="A-05", payload={"item": "I-1", "summary": "Guest checkout with card payment."})
        approvals.raise_gate(conn, bus, DEMO_ID, "merge", "Merge task T-2 (cart totals) into main", agent_id="A-05",
                             task_id="T-2", payload={"branch": "task/T-2"})
        approvals.raise_gate(conn, bus, DEMO_ID, "risky", "Run a database migration on the product table", agent_id="A-05",
                             payload={"command": "alembic upgrade head"})
        now = db.now()
        for rid, ag, calls, tin in (("R-90", "A-01", 4, 900), ("R-91", "A-05", 10, 3000)):  # usage by role
            conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, started_at, created_at)"
                         " VALUES (?,?,?,?,'plan',?,?)", (DEMO_ID, rid, db.new_uid(), ag, now, now))
            conn.execute("INSERT INTO usage_record (project_id, uid, run_id, ts, model, tokens_in, tokens_out,"
                         " calls, context_sum, context_max, created_at) VALUES (?,?,?,?,'opus',?,100,?,?,?,?)",
                         (DEMO_ID, db.new_uid(), rid, now, tin, calls, calls * 40000, 60000, now))
        conn.commit()
    finally:
        conn.close()
    return DEMO_ID


def add_events(c, rid: str, start: datetime, end: datetime) -> None:
    """An event every 20 minutes, as a working run has them: a long run with none counts as not known."""
    for n in range(1 + int((end - start).total_seconds() // 1200)):
        ts = (start + timedelta(minutes=20 * n)).isoformat()
        c.execute("INSERT INTO run_event (project_id, run_id, seq, uid, ts, kind, payload, created_at)"
                  " VALUES (?, ?, ?, ?, ?, 'assistant', '{}', ?)", (DEMO_ID, rid, n, f"{rid}-ev{n}", ts, ts))
