"""Time statistics of a project, summed by crew, agent and task from the stored segments of its ended runs.

Definitions:
- Run time is the sum of all kinds; agent time is the three work kinds (thinking, commands, tests).
- Where two runs of one agent overlap (a handoff), the time counts once, for the run that started first.
- by_work: agent time by the kind of the run: review, fixes (a builder run after a review asked for changes),
  first_build, planning or other.
- median_task_seconds: median agent time per done task (not start to merge), over `tasks_done` tasks.
"""

import sqlite3
from collections import Counter, defaultdict
from statistics import median

from fastapi import APIRouter, FastAPI

from moshpit import run_time_store
from moshpit.compare import Conn
from moshpit.gates.errors import GateError

router = APIRouter(prefix="/v1/projects/{pid}")

WORK_KINDS = ("thinking", "commands", "tests")
_PLANNING = ("analyst", "architect", "designer", "planner")


def _work_of(c: sqlite3.Connection, pid: str, run: sqlite3.Row) -> str:
    if run["role_id"] == "reviewer":
        return "review"
    if run["role_id"] in _PLANNING:
        return "planning"
    if not run["task_id"] or run["mode"] != "build":
        return "other"
    sent_back = c.execute("SELECT 1 FROM review WHERE project_id = ? AND task_id = ? AND verdict = 'changes'"
                          " AND created_at < ?", (pid, run["task_id"], run["started_at"])).fetchone()
    return "fixes" if sent_back else "first_build"


def _sums(kinds: Counter) -> dict:
    return {"kinds": dict(kinds), "run_seconds": sum(kinds.values()),
            "agent_seconds": sum(kinds[k] for k in WORK_KINDS)}


def _per_task(done: list[int]) -> dict:
    return {"tasks_done": len(done), "median_task_seconds": median(done) if done else None}


@router.get("/time")
def time_statistics(pid: str, c: sqlite3.Connection = Conn) -> dict:
    if not c.execute("SELECT 1 FROM project WHERE id = ?", (pid,)).fetchone():
        raise GateError(404, "PROJECT_NOT_FOUND", f"project '{pid}' not found")
    run_time_store.fill_missing(c, pid)
    runs = c.execute("SELECT r.id, r.agent_id, r.task_id, r.mode, r.status, r.started_at, a.role_id FROM run r"
                     " LEFT JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
                     " WHERE r.project_id = ? ORDER BY r.started_at, r.rowid", (pid,)).fetchall()
    done = {r["id"] for r in c.execute("SELECT id FROM task WHERE project_id = ? AND status = 'done'", (pid,))}
    agents: defaultdict[str, Counter] = defaultdict(Counter)
    works: defaultdict[str, Counter] = defaultdict(Counter)
    tasks: defaultdict[str, Counter] = defaultdict(Counter)
    listed: defaultdict[str, list[str]] = defaultdict(list)
    agent_tasks: defaultdict[str, Counter] = defaultdict(Counter)  # agent -> done task -> agent seconds
    counted: dict[str, int] = {}  # agent -> end of its time counted so far
    for r in runs:
        aid, tid = r["agent_id"], r["task_id"]
        if tid:
            listed[tid].append(r["id"])
        work, seen = _work_of(c, pid, r), counted.get(aid, 0)
        for s in c.execute("SELECT started, ended, kind FROM run_time WHERE project_id = ? AND run_id = ?"
                           " ORDER BY started", (pid, r["id"])).fetchall():
            seconds = s["ended"] - max(s["started"], seen)
            counted[aid] = max(counted.get(aid, 0), s["ended"])
            if seconds <= 0:
                continue
            agents[aid][s["kind"]] += seconds
            if tid:
                tasks[tid][s["kind"]] += seconds
            if s["kind"] in WORK_KINDS:
                works[aid][work] += seconds
                if tid in done:
                    agent_tasks[aid][tid] += seconds
    crew: Counter = sum(agents.values(), Counter())
    crew_tasks = [n for t in done if t in tasks and (n := sum(tasks[t][k] for k in WORK_KINDS))]
    return {
        "running": sum(r["status"] == "running" for r in runs),
        "crew": {**_sums(crew), "by_work": dict(sum(works.values(), Counter())), **_per_task(crew_tasks)},
        "agents": [{"agent_id": a, **_sums(kinds), "by_work": dict(works[a]),
                    **_per_task(list(agent_tasks[a].values()))} for a, kinds in sorted(agents.items())],
        "tasks": [{"task_id": t, "runs": ids, **_sums(tasks[t])} for t, ids in listed.items()],
    }


def install(app: FastAPI) -> None:
    app.include_router(router)
