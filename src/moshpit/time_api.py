"""Time statistics of a project, summed by crew, agent and task from the segments of its ended runs: the stored ones,
or computed for a run that has none. A read stores nothing; the server start stores the old runs.

Definitions:
- Run time is the sum of all kinds; agent time is the three work kinds (thinking, commands, tests).
- Where two runs of one agent overlap (a handoff), the time counts once, for the run that started first.
- by_work: agent time by the kind of the run: review, fixes (a builder run after a review asked for changes),
  first_build, planning or other.
- median_task_seconds: median agent time per done task (not start to merge), over `tasks_done` tasks.
- A period cuts runs at its edges; `previous` is the period of the same length before it (none for "all"). A done
  task belongs to the period in which it was marked done, with all its agent time, and is in the row of every agent
  who worked on it, also before the period: the rows' task counts can add up to more than the crew's. Hours do not:
  each second is one agent's.
- The role and model filters take whole runs, so they apply to every figure.
- Reviews of an agent: of the tasks it built whose first review is in the period. review_rounds is reviews per such
  task, first_pass the share whose first review approved. Tokens are those of the agent's runs with time in the
  period: the run's own count, else its usage records; null when neither has any.
"""

import asyncio
import contextlib
import json
import logging
import sqlite3
import threading
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median
from typing import Literal, NamedTuple

from fastapi import APIRouter, FastAPI

from moshpit import db, models, run_time, run_time_store
from moshpit.compare import Conn
from moshpit.gates import tasks
from moshpit.gates.errors import GateError

log = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/projects/{pid}")

WORK_KINDS = ("thinking", "commands", "tests")
_PLANNING = ("analyst", "architect", "designer", "planner")
PERIODS = {"24h": 24 * 3600, "7d": 7 * 24 * 3600, "30d": 30 * 24 * 3600}


class Piece(NamedTuple):
    """A segment of a run, without the part an earlier run of the same agent already counted."""
    run: str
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


def _segments(c: sqlite3.Connection, pid: str, rid: str, unstored: set[str]) -> list[tuple[int, int, str]]:
    """A run's segments. One that nobody stored is computed here: a page read stores nothing."""
    if rid in unstored:
        return run_time_store.compute(c, pid, rid) or []
    return [tuple(s) for s in c.execute("SELECT started, ended, kind FROM run_time WHERE project_id = ? AND run_id = ?"
                                        " ORDER BY started", (pid, rid)).fetchall()]


def _pieces(c: sqlite3.Connection, pid: str, runs: list[sqlite3.Row]) -> list[Piece]:
    out: list[Piece] = []
    counted: dict[str, int] = {}  # agent -> end of its time counted so far
    unstored = set(run_time_store.unstored(c, pid))
    for r in runs:
        work = _work_of(c, pid, r)
        for started, ended, kind in sorted(_segments(c, pid, r["id"], unstored)):
            seen = counted.get(r["agent_id"], 0)
            counted[r["agent_id"]] = max(seen, ended)
            if ended > max(started, seen):
                out.append(Piece(r["id"], r["agent_id"], r["task_id"], work, kind, max(started, seen), ended))
    return out


def _store_old_runs(path: Path | str, stopping: threading.Event) -> None:
    """Once per server start, in a thread: a long run takes seconds to split. No error leaves it: at the server stop
    it would skip the steps after this one. The statistics page still computes what is not stored."""
    try:
        with contextlib.closing(db.connect(path)) as c:
            for project in c.execute("SELECT id FROM project").fetchall():
                try:
                    run_time_store.fill_missing(c, project["id"], stop=stopping.is_set)
                except Exception:  # the other projects are still stored
                    c.rollback()
                    log.warning("the run times of a project were not stored", exc_info=True)
    except Exception:
        log.warning("the run times were not stored", exc_info=True)


def _done_tasks(c: sqlite3.Connection, pid: str) -> dict[str, int]:
    """Done task -> when it was last marked done (0: no record)."""
    out = {r["id"]: 0 for r in c.execute("SELECT id FROM task WHERE project_id = ? AND status = 'done'", (pid,))}
    for r in c.execute("SELECT object_id, ts FROM audit_event WHERE project_id = ? AND action = 'changed task status'"
                       " AND json_extract(detail, '$.to') = 'done' ORDER BY id", (pid,)):
        if r["object_id"] in out:
            out[r["object_id"]] = run_time.seconds(r["ts"])
    return out


def _reviews(c: sqlite3.Connection, pid: str, built: set[str], since: int, until: int | None) -> dict:
    firsts, rounds = [], 0
    for tid in built:
        rows = c.execute("SELECT verdict, created_at FROM review WHERE project_id = ? AND task_id = ?"
                         " ORDER BY created_at, rowid", (pid, tid)).fetchall()
        if rows and (until is None or since <= run_time.seconds(rows[0]["created_at"]) < until):
            firsts.append(rows[0]["verdict"])
            rounds += len(rows)
    n = len(firsts)
    return {"reviewed_tasks": n, "review_rounds": rounds / n if n else None,
            "first_pass": sum(v == "approve" for v in firsts) / n if n else None}


def _tokens(c: sqlite3.Connection, pid: str, run_ids: set[str]) -> dict:
    found: list[tuple[int, int]] = []
    for rid in run_ids:
        row = c.execute("SELECT tokens_in, tokens_out FROM run WHERE project_id = ? AND id = ?", (pid, rid)).fetchone()
        if row["tokens_in"] is None and row["tokens_out"] is None:
            row = c.execute("SELECT SUM(tokens_in) AS tokens_in, SUM(tokens_out) AS tokens_out FROM usage_record"
                            " WHERE project_id = ? AND run_id = ?", (pid, rid)).fetchone()
        if row["tokens_in"] is not None or row["tokens_out"] is not None:
            found.append((row["tokens_in"] or 0, row["tokens_out"] or 0))
    return {"tokens_in": sum(i for i, _ in found) if found else None,
            "tokens_out": sum(o for _, o in found) if found else None}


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
    for by_agent in effort.values():
        for a in by_agent:
            agents[a]  # a row also without time in the period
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
    every = c.execute("SELECT r.id, r.agent_id, r.task_id, r.mode, r.model, r.status, r.started_at, a.role_id,"
                      " a.stage_name, a.avatar FROM run r LEFT JOIN agent a ON a.project_id = r.project_id"
                      " AND a.id = r.agent_id WHERE r.project_id = ? ORDER BY r.started_at, r.rowid", (pid,)).fetchall()
    runs = [r for r in every if (not role or r["role_id"] == role)
            and (not model or (models.parse(r["model"]) is not None) == (model == "local"))]
    pieces, done = _pieces(c, pid, runs), _done_tasks(c, pid)
    length = PERIODS.get(period)
    now = run_time.seconds(db.now())
    current = _summary(pieces, done, now - length if length else 0, now if length else None)
    def figures(agent: str, since: int, until: int | None) -> dict:
        mine = [p for p in pieces if p.agent == agent and (until is None or (p.ended > since and p.started < until))]
        built = {p.task for p in pieces if p.agent == agent and p.task and p.work in ("first_build", "fixes")}
        return {**_reviews(c, pid, built, since, until), **_tokens(c, pid, {p.run for p in mine})}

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
        "agents": [{**a, **who[a["agent_id"]], **figures(a["agent_id"], now - length if length else 0,
                                                          now if length else None)} for a in current["agents"]],
        "tasks": [{"task_id": t, "runs": ids, **current["tasks"].get(t, _sums(Counter()))} for t, ids in listed.items()],
        "previous": before and {"crew": before["crew"], "agents": before["agents"]},
    }


_TASK_PARTS = ("building", "review_wait", "review", "fixes", "limit", "person", "crew_paused", "server_stopped", "unknown")
_APART = {"wait_limit": "limit", "wait_person": "person", "crew_paused": "crew_paused", "server_stopped": "server_stopped"}
_PHASE = {"first_build": "building", "fixes": "fixes", "review": "review"}


def _review_waits(c: sqlite3.Connection, pid: str, tid: str) -> list[tuple[str, str | None]]:
    """When the task was in review and had no verdict yet."""
    verdicts = [r["created_at"] for r in c.execute(
        "SELECT created_at FROM review WHERE project_id = ? AND task_id = ? ORDER BY created_at", (pid, tid))]
    out, since = [], None
    for r in c.execute("SELECT ts, json_extract(detail, '$.to') AS status FROM audit_event WHERE project_id = ?"
                       " AND object_id = ? AND action = 'changed task status' ORDER BY id", (pid, tid)):
        if since:
            out.append((since, min([v for v in verdicts if v >= since] + [r["ts"]])))
        since = r["ts"] if r["status"] == "review" else None
    if since:
        out.append((since, next((v for v in verdicts if v >= since), None)))
    return out


@router.get("/tasks/{tid}/time")
def task_time(pid: str, tid: str, c: sqlite3.Connection = Conn) -> dict:
    """One task from the start of its first builder run to its merge, each second in one part. A time the stored rows
    do not explain is `unknown`; a task that is not merged and not open ends at its last run."""
    t = tasks.get(c, pid, tid)
    unstored = set(run_time_store.unstored(c, pid))
    runs = [(r, _PHASE[work]) for r in c.execute(
        "SELECT r.id, r.task_id, r.mode, r.started_at, r.ended_at, r.status, a.role_id FROM run r LEFT JOIN agent a"
        " ON a.project_id = r.project_id AND a.id = r.agent_id WHERE r.project_id = ? AND r.task_id = ?"
        " ORDER BY r.started_at", (pid, tid)).fetchall() if (work := _work_of(c, pid, r)) in _PHASE]
    started = next((r["started_at"] for r, phase in runs if phase != "review"), None)
    if not started:
        return {"state": "no_data", "started": None, "merged": None, "parts": None}
    merged = c.execute("SELECT MIN(ts) AS ts FROM audit_event WHERE project_id = ? AND object_id = ? AND"
                       " action = 'merged task'", (pid, tid)).fetchone()["ts"]
    state = "merged" if merged else "end_unknown" if t["status"] in ("done", "cancelled") else "open"
    now = db.now()
    end = merged or (now if state == "open" else max(r["ended_at"] or r["started_at"] for r, _ in runs))
    a, b = run_time.seconds(started), run_time.seconds(end)

    def span(since: str, until: str | None, rank: int, part: str) -> tuple[int, int, int, str]:
        return run_time.seconds(since), run_time.seconds(until or now), rank, part

    # The lowest rank wins: agent work, then what is shown apart, then the rest of a run, then the gaps between runs.
    intervals = [(a, b, 9, "unknown")]
    for r, phase in runs:
        if r["status"] == "running":
            intervals.append(span(r["started_at"], None, 4, "unknown"))
        for since, until, kind in _segments(c, pid, r["id"], unstored):
            part = _APART.get(kind) or ("unknown" if kind == "unknown" else phase)
            rank = 0 if kind in WORK_KINDS else 1 if kind in _APART else 3
            intervals.append((since, until, rank, part))
    intervals += [span(w.start, w.end, 5, "person") for w in run_time_store.waits(
        c, pid, "(decided_at IS NOT NULL OR status = 'open') AND task_id = ?", tid) if w.kind == "wait_person"]
    intervals += [span(x, y, 6, "crew_paused") for x, y in run_time_store.pauses(c, pid)]
    intervals += [span(x, y, 7, "review_wait") for x, y in _review_waits(c, pid, tid)]
    # A recorded sleep is in no segment: it only takes the place of time that nothing else explains.
    intervals += [span(g["started"], g["ended"], 8, "server_stopped")
                  for g in c.execute("SELECT started, ended FROM server_gap")]
    parts = dict.fromkeys(_TASK_PARTS, 0)
    for x, y, part in run_time.flatten(a, b, intervals) if b > a else []:
        parts[part] += y - x
    return {"state": state, "started": started, "merged": merged, "parts": parts}


def install(app: FastAPI) -> None:
    app.include_router(router)
    started: list[asyncio.Task] = []

    stopping = threading.Event()

    async def start() -> None:
        stopping.clear()
        started.append(asyncio.create_task(asyncio.to_thread(_store_old_runs, app.state.db_path, stopping)))

    async def stop() -> None:
        stopping.set()
        await asyncio.gather(*started)

    app.router.on_startup.append(start)
    app.router.on_shutdown.append(stop)
