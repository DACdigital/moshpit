"""Run API under /v1. Handlers are async so they run in the same loop as the run manager."""

import asyncio
from pathlib import Path

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from moshpit.lead import LeadAgent
from moshpit.runs.manager import RunError, RunManager
from moshpit.workers.base import UnwiredGate
from moshpit.workers.claude import ClaudeAdapter

router = APIRouter(prefix="/v1")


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


@router.post("/projects/{pid}/runs", status_code=201)
async def start_run(pid: str, body: StartRun, request: Request):
    return await _mgr(request).start_run(pid, body.agent_id, body.task_id, body.prompt,
                                         actor_id=request.app.state.actor)


def list_runs_data(mgr: RunManager, pid: str, status: str | None = None, limit: int = 100) -> dict:
    """Newest first: run id, agent, status and live state. Queued runs come first with status `queued`."""
    queued = [{"id": q["run_id"], "agent_id": q["agent_id"], "status": "queued", "state": "queued",
               "position": q["position"]} for q in mgr.queued() if q.get("project_id", pid) == pid]
    with mgr._db() as c:
        sql, args = ("SELECT id, agent_id, mode, status, context_used, started_at, ended_at, exit_reason"
                     " FROM run WHERE project_id = ?"), [pid]
        if status:
            sql, args = sql + " AND status = ?", [*args, status]
        rows = c.execute(sql + " ORDER BY started_at DESC, rowid DESC LIMIT ?", [*args, max(1, min(limit, 500))])
        items = [{**dict(r), "state": mgr.run_state(pid, r["id"]) or r["status"]} for r in rows]
    return {"items": ([] if status and status != "queued" else queued) + items}


@router.get("/projects/{pid}/runs")
async def list_runs(pid: str, request: Request, status: str | None = None, limit: int = 100):
    """Newest first: run id, agent, status and live state. Queued runs come first with status `queued`."""
    return list_runs_data(_mgr(request), pid, status, limit)


@router.get("/projects/{pid}/runs/{rid}")
async def get_run(pid: str, rid: str, request: Request, after_seq: int = 0):
    return _mgr(request).get_run(pid, rid, after_seq)


@router.post("/projects/{pid}/runs/{rid}/messages", status_code=202)
async def send_message(pid: str, rid: str, body: Message, request: Request):
    queued = await _mgr(request).send_message(pid, rid, body.text)
    return {"run_id": rid, "accepted": True, "queued": queued is not None, "message_id": (queued or {}).get("id")}


@router.get("/projects/{pid}/runs/{rid}/messages")
async def queued_messages(pid: str, rid: str, request: Request):
    """Messages sent while a turn runs and not yet delivered, in order."""
    return {"items": _mgr(request).outbox(pid, rid)}


@router.post("/projects/{pid}/runs/{rid}/redirect", status_code=202)
async def redirect(pid: str, rid: str, body: Message, request: Request):
    """Interrupt the current turn, keep the run, and send the message as the next turn."""
    res = await _mgr(request).redirect(pid, rid, body.text)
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
    return await _mgr(request).resume_run(pid, rid, body.prompt if body else None)


@router.post("/projects/{pid}/lead", status_code=201)
async def start_lead(pid: str, request: Request):
    """Start the lead agent (a long-lived run with the project digest as its first prompt), if not running."""
    run_id, started = await request.app.state.lead.ensure(pid)
    return {"run_id": run_id, "started": started}


@router.get("/projects/{pid}/lead/digest")
async def lead_digest(pid: str, request: Request):
    return {"digest": request.app.state.lead.digest(pid)}


@router.get("/projects/{pid}/queue")
async def queue(pid: str, request: Request):
    return {"items": _mgr(request).queued(pid)}


@router.get("/queue")
async def global_queue(request: Request):
    """Global queue: cap, live runs, queued runs in start order and the counts per project."""
    return _mgr(request).overview_queue()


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
    mgr.recover()

    @app.exception_handler(RunError)
    async def _run_error(_: Request, e: RunError):
        return JSONResponse({"error": {"code": e.code, "message": e.message, "details": []}},
                            status_code=e.status)

    app.router.on_startup.append(lead.start)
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
