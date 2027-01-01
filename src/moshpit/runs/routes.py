"""Run API under /v1. Handlers are async so they run in the same loop as the run manager."""

import asyncio
from contextlib import closing
import json
import logging
import time
from datetime import datetime, UTC
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from moshpit import db
from moshpit import agent_counts, seat, stops
from moshpit.flow.built_update import Updates
from moshpit.flow.readers import Readers
from moshpit.lead import LeadAgent
from moshpit.loader import DEFAULT_MAX_AGENTS, LoadError, load_definition
from moshpit.runs.manager import RunError, RunManager
from moshpit.workers.base import UnwiredGate
from moshpit.workers.claude import ClaudeAdapter

router = APIRouter(prefix="/v1")
PERSON = [Depends(stops.person_request)]  # the routes where a person starts work


class StartRun(BaseModel):
    agent_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    prompt: str | None = None


class Message(BaseModel):
    text: str = Field(min_length=1)


class ResumeRun(BaseModel):
    prompt: str | None = None


def _mgr(request: Request) -> RunManager:
    return request.app.state.runs


@router.post("/projects/{pid}/runs", status_code=201, dependencies=PERSON)
async def start_run(pid: str, body: StartRun, request: Request):
    with closing(db.connect(request.app.state.db_path)) as conn:
        wrong = seat.mismatch(conn, pid, body.agent_id)
    if wrong:
        raise RunError(409, "SEAT_OWNER_MISMATCH", wrong)
    return await _mgr(request).start_run(pid, body.agent_id, body.task_id, body.prompt,
                                         actor_id=request.app.state.actor, manual=True)


def _k(n: int) -> str:
    """Whole thousands, halves round up: 1500 is 2k. A million or more is `1M` or `1.5M`."""
    if n >= 999_500:
        return f"{int(n / 100_000 + 0.5) / 10:g}M"
    return f"{int(n / 1000 + 0.5)}k" if n >= 1000 else str(n)


def context_label(fraction: float | None, tokens: int | None, window: int | None) -> str | None:
    """`82% (328k of 400k)`. A row stored before the window was kept has only the fraction: `50% (window unknown)`.
    The window is never guessed."""
    if fraction is None:
        return None
    pct = f"{round(fraction * 100)}%"
    if tokens is None or not window:
        return f"{pct} (window unknown)"
    return f"{pct} ({_k(tokens)} of {_k(window)})"


def context_age_s(mgr: RunManager, c, pid: str, run_id: str) -> float | None:
    """Seconds since the last context reading of a run that is not live (the stored value is then a past reading).
    The reading time is the last turn end that carried a context; None for a live run or one with no reading."""
    if mgr.run_state(pid, run_id) is not None:
        return None
    ev = c.execute("SELECT ts FROM run_event WHERE project_id = ? AND run_id = ? AND kind = 'turn_end'"
                   " AND json_extract(payload, '$.context') IS NOT NULL ORDER BY seq DESC LIMIT 1", (pid, run_id)).fetchone()
    if ev is None:
        return None
    try:
        return max(0.0, time.time() - datetime.fromisoformat(ev["ts"]).timestamp())
    except ValueError:
        return None


def _running_turn(c, pid: str, run_id: str) -> list[dict]:
    """The call records of the turn a working run is in, the latest one of each model call: no usage row has them yet.
    A turn's total (`usage`) or its end takes their place."""
    calls = {}
    for r in c.execute(
            "SELECT payload FROM run_event WHERE project_id = ? AND run_id = ? AND kind = 'system'"
            " AND json_extract(payload, '$.event') = 'call_usage' AND seq > (SELECT COALESCE(MAX(seq), 0)"
            " FROM run_event WHERE project_id = ? AND run_id = ? AND kind IN ('usage', 'turn_end')) ORDER BY seq",
            (pid, run_id, pid, run_id)):
        p = json.loads(r["payload"])
        calls[p["call"]] = p
    return list(calls.values())


def list_runs_data(mgr: RunManager, pid: str, status: str | None = None, limit: int = 100) -> dict:
    """Newest first: run id, agent, status and live state. Queued runs come first with status `queued`."""
    queued = [{"id": q["run_id"], "agent_id": q["agent_id"], "status": "queued", "state": "queued",
               "position": q["position"], "context_age_s": None} for q in mgr.queued() if q.get("project_id", pid) == pid]
    with mgr._db() as c:
        sql, args = ("SELECT id, agent_id, task_id, mode, status, context_used, context_tokens, context_window,"
                     " started_at, ended_at, exit_reason, tokens_per_s"
                     " FROM run WHERE project_id = ?"), [pid]
        if status:
            sql, args = sql + " AND status = ?", [*args, status]
        rows = c.execute(sql + " ORDER BY started_at DESC, rowid DESC LIMIT ?", [*args, max(1, min(limit, 500))])
        rows = [dict(r) for r in rows]
        use = {u["run_id"]: u for u in c.execute(
            "SELECT run_id, COALESCE(SUM(calls), 0) AS calls, COALESCE(SUM(tokens_in), 0) AS tin,"
            " COALESCE(SUM(tokens_out), 0) AS tout, COALESCE(SUM(context_sum), 0) AS csum,"
            " COALESCE(MAX(context_max), 0) AS cmax FROM usage_record WHERE project_id = ? GROUP BY run_id", (pid,))}
        stale = mgr.stale_runs(c, pid)
        agents = {a["id"]: a for a in c.execute(
            "SELECT id, status, step, started_at FROM agent WHERE project_id = ?", (pid,))}
        silent = mgr.silent_runs(pid)
        items = []
        for r in rows:
            u = use.get(r["id"])  # read before the call records: a turn that ends in between is not counted twice
            now = _running_turn(c, pid, r["id"]) if (pid, r["id"]) in mgr.live else []
            contexts = [x["tokens_in"] + x["cache_read"] + x["cache_write"] for x in now]
            calls = (u["calls"] if u else 0) + len(now)
            csum = (u["csum"] if u else 0) + sum(contexts)
            items.append({**r, "context_label": context_label(r["context_used"], r["context_tokens"], r["context_window"]),
                          "context_age_s": context_age_s(mgr, c, pid, r["id"]),
                          "state": agent_counts.shown_state(mgr.run_state(pid, r["id"]), agents.get(r["agent_id"]))
                          or ("stale" if r["id"] in stale else r["status"]),
                          "silent": silent.get(r["id"], ("", None))[1], "calls": calls,
                          "tokens_in": (u["tin"] if u else 0) + sum(x["tokens_in"] for x in now),
                          "tokens_out": (u["tout"] if u else 0) + sum(x["tokens_out"] for x in now),
                          "avg_context": round(csum / calls) if calls else 0,
                          "max_context": max([u["cmax"] if u else 0, *contexts])})
    return {"items": ([] if status and status != "queued" else queued) + items}


LEAD_CONTEXT_MAX = 150_000  # default for the lead's average context per call
log = logging.getLogger("moshpit.runs")
_load_warned: set[tuple[str, str]] = set()  # (project id, message) pairs already logged, so the poll does not spam the log


def usage_by_role(mgr: RunManager, pid: str, since: str | None = None) -> dict:
    """Tokens per role from usage_record. Context per call is input + cache read + cache write.
    share is the role's part of all tokens. The lead flags are the done-check: the lead uses less than the workers
    and its average context per call stays under `lead.avg_context_max` of project.yaml (default 150000).
    `warnings` lists a project.yaml load failure (the default limit is used) and a lead role without usage."""
    since_ts = None
    if since:
        try:  # a "+" in a query string arrives as a space; ts is stored as UTC seconds
            dt = datetime.fromisoformat(since.strip().replace(" ", "+").replace("Z", "+00:00"))
        except ValueError:
            raise RunError(422, "BAD_SINCE", "since must be an ISO date or time")
        since_ts = (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).astimezone(UTC).isoformat(timespec="seconds")
    with mgr._db() as c:
        proj = c.execute("SELECT repo_path, lead_role FROM project WHERE id = ?", (pid,)).fetchone()
        if proj is None:
            raise RunError(404, "NO_PROJECT", f"project {pid} not found")
        rows = c.execute(
            "SELECT a.role_id AS role, COUNT(DISTINCT u.run_id) AS runs, COALESCE(SUM(u.calls), 0) AS calls,"
            " SUM(u.tokens_in) AS input, SUM(u.tokens_out) AS output, COALESCE(SUM(u.tokens_cache_read), 0) AS cache_read,"
            " COALESCE(SUM(u.tokens_cache_write), 0) AS cache_write, COALESCE(SUM(u.context_sum), 0) AS csum,"
            " COALESCE(MAX(u.context_max), 0) AS max_context, GROUP_CONCAT(DISTINCT u.model) AS models"
            " FROM usage_record u JOIN run r ON r.project_id = u.project_id AND r.id = u.run_id"
            " JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
            " WHERE u.project_id = ? AND (? IS NULL OR u.ts >= ?) GROUP BY a.role_id ORDER BY a.role_id",
            (pid, since_ts, since_ts)).fetchall()
    warnings: list[str] = []  # things the caller should see, plain strings
    limit = LEAD_CONTEXT_MAX
    try:
        limit = load_definition(proj["repo_path"]).project.lead.avg_context_max
    except (LoadError, OSError, ValueError) as e:
        problem = e.problems[0] if isinstance(e, LoadError) else str(e)
        w = f"project definition could not be loaded ({problem}): lead.avg_context_max falls back to the default {LEAD_CONTEXT_MAX}"
        if (pid, w) not in _load_warned:  # the Runs page polls this endpoint; log each problem once per project
            _load_warned.add((pid, w))
            log.warning(w)
        warnings.append(w)
    total = sum(r["input"] + r["output"] + r["cache_read"] + r["cache_write"] for r in rows)
    roles = []
    for r in rows:
        tokens = r["input"] + r["output"] + r["cache_read"] + r["cache_write"]
        roles.append({"role": r["role"], "models": sorted((r["models"] or "").split(",")) if r["models"] else [],
                      "runs": r["runs"], "calls": r["calls"], "input": r["input"], "output": r["output"],
                      "cache_read": r["cache_read"], "cache_write": r["cache_write"],
                      "avg_context": round(r["csum"] / r["calls"]) if r["calls"] else 0,
                      "max_context": r["max_context"], "share": round(tokens / total, 4) if total else 0.0})
    lead = next((r for r in roles if r["role"] == proj["lead_role"]), None)
    if lead is None and roles:  # other roles used tokens but the lead did not
        warnings.append(f"lead role '{proj['lead_role']}' has no usage although other roles do")
    lead_share = lead["share"] if lead else 0.0
    return {"since": since_ts, "roles": roles, "lead_avg_context_max": limit,
            "lead_avg_context": lead["avg_context"] if lead else None,
            "lead_share_ok": lead_share < 1 - lead_share if lead else True,
            "lead_avg_context_ok": lead["avg_context"] < limit if lead and lead["calls"] else True,
            "warnings": warnings}


@router.get("/projects/{pid}/usage/roles")
async def usage_roles(pid: str, request: Request, since: str | None = None):
    """Per role: runs, calls, tokens, average and max context per call, share; plus the lead done-check flags."""
    return usage_by_role(_mgr(request), pid, since)


@router.get("/projects/{pid}/runs")
async def list_runs(pid: str, request: Request, status: str | None = None, limit: int = 100):
    """Newest first: run id, agent, status and live state. Queued runs come first with status `queued`."""
    return list_runs_data(_mgr(request), pid, status, limit)


@router.get("/projects/{pid}/runs/{rid}")
async def get_run(pid: str, rid: str, request: Request, after_seq: int = Query(0, ge=0, le=db.INT64_MAX)):
    """after_seq is a run_event seq: sqlite binds it as an int64, so one past either edge raises OverflowError and the
    run answers 500, and below zero there is no such seq. The Query bound turns both ends into the usual 422."""
    mgr = _mgr(request)
    run = mgr.get_run(pid, rid, after_seq)
    with mgr._db() as c:
        age = context_age_s(mgr, c, pid, rid)
    return {**run, "context_age_s": age, "context_label": context_label(run.get("context_used"), run.get("context_tokens"), run.get("context_window")),
            "context_peak_label": context_label(run.get("context_peak"), run.get("context_peak_tokens"), run.get("context_peak_window"))}


@router.post("/projects/{pid}/runs/{rid}/messages", status_code=202)
async def send_message(pid: str, rid: str, body: Message, request: Request):
    queued = await _mgr(request).send_message(pid, rid, body.text, person=True)
    return {"run_id": rid, "accepted": True, "queued": queued is not None, "message_id": (queued or {}).get("id")}


@router.get("/projects/{pid}/runs/{rid}/messages")
async def queued_messages(pid: str, rid: str, request: Request):
    """Messages sent while a turn runs and not yet delivered, in order."""
    return {"items": _mgr(request).outbox(pid, rid)}


@router.post("/projects/{pid}/runs/{rid}/redirect", status_code=202)
async def redirect(pid: str, rid: str, body: Message, request: Request):
    """Interrupt the current turn, keep the run, and send the message as the next turn."""
    res = await _mgr(request).redirect(pid, rid, body.text, person=True)
    return {"run_id": rid, "accepted": True, **res}


@router.post("/projects/{pid}/runs/{rid}/interrupt", status_code=202)
async def interrupt(pid: str, rid: str, request: Request):
    await _mgr(request).interrupt(pid, rid)
    return {"run_id": rid, "accepted": True}


@router.post("/projects/{pid}/runs/{rid}/stop", status_code=202)
async def stop(pid: str, rid: str, request: Request):
    await _mgr(request).stop(pid, rid)
    return {"run_id": rid, "accepted": True}


@router.post("/projects/{pid}/runs/{rid}/resume", status_code=201)
async def resume(pid: str, rid: str, request: Request, body: ResumeRun | None = None):
    return await _mgr(request).resume_run(pid, rid, body.prompt if body else None, manual=True)


@router.post("/projects/{pid}/lead", status_code=201)
async def start_lead(pid: str, request: Request):
    """Start the lead agent (a long-lived run with the project digest as its first prompt), if not running. `state`
    says what became of it: a start can also be queued or fail, then with the `reason`."""
    run_id, started = await request.app.state.lead.ensure(pid, manual=True)
    mgr = _mgr(request)
    # what became of the start, not what the agent does now: a lead that waits for a message still runs
    state, reason = mgr.run_state(pid, run_id) or mgr.get_run(pid, run_id)["state"], None
    if state == "failed":
        with closing(db.connect(request.app.state.db_path)) as c:
            row = c.execute("SELECT a.step FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
                            " WHERE r.project_id = ? AND r.id = ?", (pid, run_id)).fetchone()
        reason = row["step"] if row else None
    return {"run_id": run_id, "started": started, "state": state, "reason": reason}


@router.get("/projects/{pid}/lead/digest")
async def lead_digest(pid: str, request: Request):
    return {"digest": request.app.state.lead.digest(pid)}


@router.get("/projects/{pid}/queue")
async def queue(pid: str, request: Request):
    return {"items": _mgr(request).queued(pid)}


@router.get("/queue")
async def global_queue(request: Request):
    """Global queue: cap (null: no global limit), live runs, queued runs in start order, the counts per project,
    the live split between busy projects and the default for max agents at once (for the wizard)."""
    return {**_mgr(request).overview_queue(), "default_max_agents": DEFAULT_MAX_AGENTS}


@router.post("/stop-all")
async def stop_all(request: Request):
    """Kill the amps: stop every live run and drop every queued run, in every project."""
    return await _mgr(request).kill_all()


@router.get("/usage/meter")
async def meter(request: Request):
    """Latest 5-hour and weekly plan utilization per seat."""
    return {"seats": _mgr(request).meter()}


def install(app: FastAPI, adapter=None, gate=None, data_dir: Path | None = None, lead_auto: bool = False,
            meter_poll_s: float | None = None, **manager_kw) -> RunManager:
    """Add the run routes. `gate` is a GateClient (default: app.state.gate_client, the real gate engine).
    `lead_auto`: start the lead agent on demand when an approval goes to the lead.
    `meter_poll_s`: poll the seat windows at each run start and every this many seconds."""
    mgr = RunManager(app.state.db_path, app.state.bus, adapter or ClaudeAdapter(),
                     gate or getattr(app.state, "gate_client", None) or UnwiredGate(),
                     data_dir or Path.home() / ".moshpit", poll_on_start=bool(meter_poll_s), **manager_kw)
    app.state.runs = mgr
    app.state.lead = lead = LeadAgent(lambda: app.state.runs, app.state.db_path, app.state.bus,
                                      auto_start=lead_auto)
    mgr.lead_exit_hook = lead.on_lead_exit
    mgr.lead_gone_hook = lead.escalate_run_ended
    mgr.lead_worked_hook = lead.lead_worked
    mgr.recover()
    app.state.readers = readers = Readers(lambda: app.state.runs)  # reading_routes.py starts and stops a reading
    app.router.on_startup.append(readers.resume)
    app.state.updates = updates = Updates(lambda: app.state.runs, lambda: app.state.updates_on, app.state.bus)
    readers.other_ended = updates.ended
    app.router.on_startup.append(updates.start)
    app.router.on_shutdown.append(updates.close)

    @app.exception_handler(RunError)
    async def _run_error(_: Request, e: RunError):
        return JSONResponse({"error": {"code": e.code, "message": e.message, "details": []}},
                            status_code=e.status)

    app.router.on_startup.append(lead.start)

    async def start_task_watch() -> None:
        app.state.task_watch = asyncio.create_task(app.state.runs.watch_tasks())
        app.state.silent_watch = asyncio.create_task(app.state.runs.watch_silent())

    async def stop_task_watch() -> None:
        for name in ("task_watch", "silent_watch"):
            if task := getattr(app.state, name, None):
                task.cancel()

    app.router.on_startup.append(start_task_watch)
    app.router.on_shutdown.append(stop_task_watch)
    if meter_poll_s:
        mgr.align_stale(meter_poll_s)

        async def start_meter() -> None:
            app.state.meter_task = asyncio.create_task(app.state.runs.meter_loop(meter_poll_s))

        async def stop_meter() -> None:
            task = getattr(app.state, "meter_task", None)
            if task:
                task.cancel()

        app.router.on_startup.append(start_meter)
        app.router.on_shutdown.append(stop_meter)
    app.router.on_shutdown.append(lead.stop)
    async def stop_runs() -> None:
        await app.state.runs.stop_all()

    app.router.on_shutdown.append(stop_runs)

    app.include_router(router)
    return mgr
