"""Compare view: the agents of one role side by side. Read only; every number comes from existing tables.

Definitions:
- A task belongs to an agent through task.agent_id. Open means not done and not cancelled.
- first_pass: of the tasks that have a review, the share whose first review (oldest) is "approve".
- test_fail_rate: (fail + error) / (pass + fail + error) over the test results of the agent's tasks.
- stuck: approvals of the stuck gate raised by the agent, without a question. The run manager raises one each
  time the agent goes stuck (ended without done, task too big). Questions (moshpit_ask, AskUserQuestion) also use the
  stuck gate and are not counted.
- cost comes from usage_record joined to run.agent_id (micro-USD, shown as USD).
- median_run_min: median of ended_at - started_at over the agent's runs that have ended, in minutes.
"""

import json
import sqlite3
from datetime import datetime
from statistics import median
from typing import Iterator

from fastapi import APIRouter, Depends, FastAPI, Request

from moshpit import db
from moshpit.gates.errors import GateError
from moshpit.run_time import seconds

router = APIRouter(prefix="/v1/projects/{pid}")


def _conn(request: Request) -> Iterator[sqlite3.Connection]:
    c = db.connect(request.app.state.db_path)
    try:
        yield c
    finally:
        c.close()


Conn = Depends(_conn)

# The stuck gates of an agent that went stuck: questions use the same gate.
STUCK = ("gate = 'stuck' AND json_extract(payload, '$.questions') IS NULL"
         " AND json_extract(payload, '$.question') IS NULL")


def _minutes(start: str, end: str) -> float:
    return (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() / 60


def _agent_row(c: sqlite3.Connection, pid: str, a: sqlite3.Row) -> dict:
    aid = a["id"]
    one = lambda sql, *args: c.execute(sql, (pid, aid, *args)).fetchone()[0]  # noqa: E731
    runs = one("SELECT COUNT(*) FROM run WHERE project_id = ? AND agent_id = ?")
    done = one("SELECT COUNT(*) FROM task WHERE project_id = ? AND agent_id = ? AND status = 'done'")
    open_ = one("SELECT COUNT(*) FROM task WHERE project_id = ? AND agent_id = ? AND status NOT IN ('done','cancelled')")

    # first review of every reviewed task of the agent
    firsts = [r["verdict"] for r in c.execute(
        "SELECT v.verdict FROM review v JOIN task t ON t.project_id = v.project_id AND t.id = v.task_id"
        " WHERE t.project_id = ? AND t.agent_id = ?"
        " AND v.rowid = (SELECT w.rowid FROM review w WHERE w.project_id = v.project_id AND w.task_id = v.task_id"
        "                ORDER BY w.created_at, w.rowid LIMIT 1)", (pid, aid))]
    first_pass = sum(v == "approve" for v in firsts) / len(firsts) if firsts else None

    tr = c.execute(
        "SELECT SUM(r.outcome IN ('fail','error')) AS bad, COUNT(*) AS n FROM test_result r"
        " JOIN task t ON t.project_id = r.project_id AND t.id = r.task_id"
        " WHERE t.project_id = ? AND t.agent_id = ? AND r.outcome != 'skipped'", (pid, aid)).fetchone()
    fail_rate = tr["bad"] / tr["n"] if tr["n"] else None

    stuck = one(f"SELECT COUNT(*) FROM approval WHERE project_id = ? AND agent_id = ? AND {STUCK}")

    micro = one("SELECT COALESCE(SUM(u.cost_estimate_usd_micro), 0) FROM usage_record u"
                " JOIN run r ON r.project_id = u.project_id AND r.id = u.run_id"
                " WHERE r.project_id = ? AND r.agent_id = ?")
    cost = micro / 1_000_000

    gaps = [(seconds(g["started"]), seconds(g["ended"])) for g in c.execute("SELECT started, ended FROM server_gap")]
    spans = []
    for r in c.execute("SELECT started_at, ended_at FROM run WHERE project_id = ? AND agent_id = ? AND ended_at IS NOT NULL",
                       (pid, aid)):
        start, end = seconds(r["started_at"]), seconds(r["ended_at"])
        slept = sum(max(0, min(end, b) - max(start, a)) for a, b in gaps)  # the server did not run then
        spans.append(_minutes(r["started_at"], r["ended_at"]) - slept / 60)
    return {
        "agent": {"id": aid, "stage_name": a["stage_name"], "avatar": json.loads(a["avatar"] or "{}")},
        "runs": runs, "tasks_done": done, "tasks_open": open_,
        "first_pass": first_pass, "test_fail_rate": fail_rate, "stuck": stuck,
        "cost_usd": cost, "cost_per_done_usd": cost / done if done else None,
        "median_run_min": median(spans) if spans else None,
    }


@router.get("/compare")
def compare(pid: str, request: Request, role: str | None = None, c: sqlite3.Connection = Conn):
    """One row per agent of a role. Without `role`, the build role with the most agents is used.
    `roles` lists the role ids that have two or more agents, for a picker."""
    if not c.execute("SELECT 1 FROM project WHERE id = ?", (pid,)).fetchone():
        raise GateError(404, "PROJECT_NOT_FOUND", f"project '{pid}' not found")
    counts = c.execute(
        "SELECT r.id, r.mode, COUNT(a.id) AS n FROM role r LEFT JOIN agent a"
        " ON a.project_id = r.project_id AND a.role_id = r.id"
        " WHERE r.project_id = ? GROUP BY r.id ORDER BY n DESC, r.id", (pid,)).fetchall()
    roles = sorted(r["id"] for r in counts if r["n"] >= 2)
    if role is None:
        build = [r for r in counts if r["mode"] == "build"]
        role = build[0]["id"] if build else (counts[0]["id"] if counts else None)
    elif role not in {r["id"] for r in counts}:
        raise GateError(404, "ROLE_NOT_FOUND", f"role '{role}' not found")
    agents = c.execute("SELECT * FROM agent WHERE project_id = ? AND role_id = ? ORDER BY id", (pid, role)).fetchall()
    return {"role": role, "roles": roles, "agents": [_agent_row(c, pid, a) for a in agents]}


def install(app: FastAPI) -> None:
    app.include_router(router)
