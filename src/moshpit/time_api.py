"""Time statistics of a project, summed by crew, agent and task from the stored segments of its ended runs.

Definitions:
- Run time is the sum of all kinds; agent time is the three work kinds (thinking, commands, tests).
- Where two runs of one agent overlap (a handoff), the time counts once, for the run that started first.
- by_work: agent time by the kind of the run: review, fixes (a builder run after a review asked for changes),
  first_build, planning or other.
- median_task_seconds: median agent time per done task (not start to merge), over `tasks_done` tasks.
- A period cuts runs at its edges; `previous` is the period of the same length before it (none for "all"). A done
  task belongs to the period in which it was marked done, with all its agent time.
- The role and model filters take whole runs, so they apply to every figure.
"""

import json
import sqlite3
from collections import Counter, defaultdict
from statistics import median
from typing import Literal, NamedTuple

from fastapi import APIRouter, FastAPI

from moshpit import db, models, run_time, run_time_store
from moshpit.compare import Conn
from moshpit.gates.errors import GateError

router = APIRouter(prefix="/v1/projects/{pid}")

WORK_KINDS = ("thinking", "commands", "tests")
_PLANNING = ("analyst", "architect", "designer", "planner")
PERIODS = {"24h": 24 * 3600, "7d": 7 * 24 * 3600, "30d": 30 * 24 * 3600}


class Piece(NamedTuple):
    """A segment of a run, without the part an earlier run of the same agent already counted."""
    agent: str
    task: str | None
    work: str
    kind: str
    started: int
    ended: int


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


def _pieces(c: sqlite3.Connection, pid: str, runs: list[sqlite3.Row]) -> list[Piece]:
    out: list[Piece] = []
    counted: dict[str, int] = {}  # agent -> end of its time counted so far
    for r in runs:
        work = _work_of(c, pid, r)
        for s in c.execute("SELECT started, ended, kind FROM run_time WHERE project_id = ? AND run_id = ?"
                           " ORDER BY started", (pid, r["id"])).fetchall():
            seen = counted.get(r["agent_id"], 0)
            counted[r["agent_id"]] = max(seen, s["ended"])
            if s["ended"] > max(s["started"], seen):
                out.append(Piece(r["agent_id"], r["task_id"], work, s["kind"], max(s["started"], seen), s["ended"]))
    return out


def _done_tasks(c: sqlite3.Connection, pid: str) -> dict[str, int]:
    """Done task -> when it was last marked done (0: no record)."""
    out = {r["id"]: 0 for r in c.execute("SELECT id FROM task WHERE project_id = ? AND status = 'done'", (pid,))}
    for r in c.execute("SELECT object_id, ts FROM audit_event WHERE project_id = ? AND action = 'changed task status'"
                       " AND json_extract(detail, '$.to') = 'done' ORDER BY id", (pid,)):
        if r["object_id"] in out:
            out[r["object_id"]] = run_time.seconds(r["ts"])
    return out


def _summary(pieces: list[Piece], done: dict[str, int], since: int, until: int | None) -> dict:
    """Crew, agents and tasks of the time in [since, until); no `until`: everything."""
    agents: defaultdict[str, Counter] = defaultdict(Counter)
    works: defaultdict[str, Counter] = defaultdict(Counter)
    tasks: defaultdict[str, Counter] = defaultdict(Counter)
    effort: defaultdict[str, Counter] = defaultdict(Counter)  # done task -> agent -> agent seconds, never cut
    for p in pieces:
        if p.task in done and p.kind in WORK_KINDS and (until is None or since <= done[p.task] < until):
            effort[p.task][p.agent] += p.ended - p.started
        seconds = p.ended - p.started if until is None else min(p.ended, until) - max(p.started, since)
        if seconds <= 0:
            continue
        agents[p.agent][p.kind] += seconds
        if p.task:
            tasks[p.task][p.kind] += seconds
        if p.kind in WORK_KINDS:
            works[p.agent][p.work] += seconds
    crew: Counter = sum(agents.values(), Counter())
    return {
        "crew": {**_sums(crew), "by_work": dict(sum(works.values(), Counter())),
                 **_per_task([sum(e.values()) for e in effort.values()])},
        "agents": [{"agent_id": a, **_sums(kinds), "by_work": dict(works[a]),
                    **_per_task([e[a] for e in effort.values() if a in e])} for a, kinds in sorted(agents.items())],
        "tasks": {t: _sums(kinds) for t, kinds in tasks.items()},
    }


@router.get("/time")
def time_statistics(pid: str, period: Literal["24h", "7d", "30d", "all"] = "all", role: str | None = None,
                    model: Literal["local", "claude"] | None = None, c: sqlite3.Connection = Conn) -> dict:
    if not c.execute("SELECT 1 FROM project WHERE id = ?", (pid,)).fetchone():
        raise GateError(404, "PROJECT_NOT_FOUND", f"project '{pid}' not found")
    run_time_store.fill_missing(c, pid)
    every = c.execute("SELECT r.id, r.agent_id, r.task_id, r.mode, r.model, r.status, r.started_at, a.role_id,"
                      " a.stage_name, a.avatar FROM run r LEFT JOIN agent a ON a.project_id = r.project_id"
                      " AND a.id = r.agent_id WHERE r.project_id = ? ORDER BY r.started_at, r.rowid", (pid,)).fetchall()
    runs = [r for r in every if (not role or r["role_id"] == role)
            and (not model or (models.parse(r["model"]) is not None) == (model == "local"))]
    pieces, done = _pieces(c, pid, runs), _done_tasks(c, pid)
    length = PERIODS.get(period)
    now = run_time.seconds(db.now())
    current = _summary(pieces, done, now - length if length else 0, now if length else None)
    who = {r["agent_id"]: {"name": r["stage_name"], "role_id": r["role_id"],
                           "avatar": json.loads(r["avatar"] or "{}")} for r in runs}
    listed: defaultdict[str, list[str]] = defaultdict(list)
    for r in runs:
        if r["task_id"]:
            listed[r["task_id"]].append(r["id"])
    before = _summary(pieces, done, now - 2 * length, now - length) if length else None
    return {
        "running": sum(r["status"] == "running" for r in runs),
        "roles": sorted({r["role_id"] for r in every if r["role_id"]}),
        "crew": current["crew"],
        "agents": [{**a, **who[a["agent_id"]]} for a in current["agents"]],
        "tasks": [{"task_id": t, "runs": ids, **current["tasks"].get(t, _sums(Counter()))} for t, ids in listed.items()],
        "previous": before and {"crew": before["crew"], "agents": before["agents"]},
    }


def install(app: FastAPI) -> None:
    app.include_router(router)
