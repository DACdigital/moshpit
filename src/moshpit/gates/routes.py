"""API routes for gates: approvals, gate preview, autonomy switch and task transitions."""

import contextlib
import sqlite3
from typing import Iterator, Literal

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from moshpit import db
from moshpit.fs_routes import refuse_unless_operator_ui
from moshpit.gates import approvals, tasks
from moshpit.gates.autonomy import set_autonomy, set_mcp_can_decide
from moshpit.gates.engine import load_policy, preview
from moshpit.gates.errors import GateError, StepFailed


class Decide(BaseModel):
    outcome: Literal["approve", "reject", "answer", "withdraw", "hold"]
    until: str | None = None  # with hold: the task the merge waits for
    decider_kind: Literal["human", "lead"] = "human"  # lead is refused: the lead decides in its own session
    note: str | None = None
    answer: dict | str | list | None = None
    covers: str | None = None  # on approve, remember it as a decision covering matching gates
    seen: dict[str, str] | None = None  # to sign Discovery: the fingerprint of the documents the person read


def check_covers(outcome: str, covers: str | None) -> str | None:
    """Validate before deciding, so a bad Covers line never leaves a decided gate without its decision."""
    if not (covers or "").strip():
        return None
    if outcome != "approve":
        raise GateError(422, "COVERS_ON_APPROVE_ONLY", "only an approval can be remembered for matching gates")
    from moshpit.gates import cover
    try:
        cover.parse(covers)
    except cover.CoverError as e:
        raise GateError(422, "COVERS_TOO_WIDE", str(e))
    return (covers or "").strip()


class Note(BaseModel):
    note: str | None = None


class SetAutonomy(BaseModel):
    autonomy: Literal["supervised", "autonomous"]


class SetMcpCanDecide(BaseModel):
    mcp_can_decide: bool


class Transition(BaseModel):
    to: str
    note: str | None = None


router = APIRouter(prefix="/v1/projects/{pid}")


def _conn(request: Request) -> Iterator[sqlite3.Connection]:
    conn = db.connect(request.app.state.db_path)
    try:
        yield conn
    finally:
        conn.close()


Conn = Depends(_conn)


def _check_project(conn, pid: str) -> None:
    if not conn.execute("SELECT 1 FROM project WHERE id = ?", (pid,)).fetchone():
        raise GateError(404, "PROJECT_NOT_FOUND", f"project '{pid}' not found")


def _refuse_prompt_change(conn, pid: str, aid: str, request: Request) -> JSONResponse | None:
    """A decision that writes a prompt or a role comes from the UI only, like a save in the prompt editor. So does the
    yes to a change of a signed scenario, like its order."""
    a = approvals.get(conn, pid, aid)
    if approvals.saves_a_file(a) or a["gate"] == "scenario_change":
        return refuse_unless_operator_ui(request)
    return None


@router.get("/approvals/{aid}")
def get_approval(pid: str, aid: str, conn: sqlite3.Connection = Conn):
    _check_project(conn, pid)
    return approvals.get(conn, pid, aid)


@router.post("/approvals/{aid}/decide")
def decide(pid: str, aid: str, body: Decide, request: Request, conn: sqlite3.Connection = Conn):
    _check_project(conn, pid)
    if body.decider_kind != "human":
        raise GateError(403, "LEAD_SESSION_ONLY", "the HTTP API decides as the human; the lead agent decides "
                        "through moshpit_decide in its own session")
    covers = check_covers(body.outcome, body.covers)
    if body.outcome == "approve" and (refused := _refuse_prompt_change(conn, pid, aid, request)):
        return refused
    flow = getattr(request.app.state, "flow", None)
    fx: dict = {}

    def effects(a: dict) -> None:
        if not flow:
            return
        fx.update(flow.after_decision(conn, a) or {})  # project flow: accept design, write vision, merge
        if covers:
            try:
                fx["decision"] = flow.record_cover(conn, a, covers, by="human")
            except StepFailed as e:  # the gate is decided; say the cover was not saved instead of a 500
                fx["decision_error"] = e.message  # already cleaned up, short, no path

    a = approvals.decide(conn, request.app.state.bus, pid, aid, body.outcome, decider_kind="human",
                         decider_id=request.app.state.actor, note=body.note, answer=body.answer, effects=effects,
                         seen=body.seen, until=body.until)
    mgr = getattr(request.app.state, "runs", None)
    stopped = None
    with contextlib.suppress(sqlite3.Error):  # the decision is made: a read that fails here must not say otherwise
        stopped = mgr.stopped_line(pid) if mgr else None
    if stopped:  # the answer is saved, and no lead starts on it
        a = {**a, "stopped": stopped}
    return {**a, "effects": fx} if fx else a


@router.post("/approvals/{aid}/reverse")
def reverse(pid: str, aid: str, body: Note, request: Request, conn: sqlite3.Connection = Conn):
    _check_project(conn, pid)
    if refused := _refuse_prompt_change(conn, pid, aid, request):
        return refused
    a = approvals.reverse(conn, request.app.state.bus, pid, aid, decider_id=request.app.state.actor,
                          note=body.note)
    flow = getattr(request.app.state, "flow", None)
    if flow and a["gate"] == "phase" and a["payload"].get("phase_id") == "design":
        flow.design_reversed(pid)
    return a


@router.post("/approvals/{aid}/take-over")
def take_over(pid: str, aid: str, request: Request, conn: sqlite3.Connection = Conn):
    _check_project(conn, pid)
    return approvals.take_over(conn, request.app.state.bus, pid, aid, decider_id=request.app.state.actor)


@router.post("/approvals/{aid}/escalate")
def escalate(pid: str, aid: str):
    """Not available over HTTP: the lead agent escalates with moshpit_escalate in its own session.
    A human who wants the decision uses take-over."""
    raise GateError(403, "LEAD_SESSION_ONLY", "only the lead agent's session can escalate; a human uses take-over")


@router.get("/gates/preview")
def gate_preview(pid: str, gate: str, role: str | None = None, action: str | None = None,
                 autonomy: Literal["supervised", "autonomous"] | None = None,
                 usd_per_task: float | None = Query(None), gpu_hours_per_task: float | None = Query(None),
                 conn: sqlite3.Connection = Conn):
    """Who decides for `role` doing `action` at `gate`. `autonomy` defaults to the project's."""
    _check_project(conn, pid)
    if gate not in approvals.GATES:
        raise GateError(422, "UNKNOWN_GATE", f"unknown gate '{gate}'")
    policy, current = load_policy(conn, pid)
    amount = {k: v for k, v in (("usd_per_task", usd_per_task),
                                ("gpu_hours_per_task", gpu_hours_per_task)) if v is not None}
    return preview(policy, gate=gate, role=role, action=action, autonomy=autonomy or current,
                   amount=amount or None) | {"autonomy": autonomy or current}


@router.get("/autonomy")
def get_autonomy(pid: str, conn: sqlite3.Connection = Conn):
    _check_project(conn, pid)
    return {"autonomy": conn.execute("SELECT autonomy FROM project WHERE id = ?", (pid,)).fetchone()[0]}


@router.put("/autonomy")
def put_autonomy(pid: str, body: SetAutonomy, request: Request, conn: sqlite3.Connection = Conn):
    res = set_autonomy(conn, request.app.state.bus, pid, body.autonomy, actor_id=request.app.state.actor)
    flow = getattr(request.app.state, "flow", None)
    if flow and res["changed"] and body.autonomy == "autonomous":
        flow.autonomy_switched(pid)
    return res


@router.get("/mcp-can-decide")
def get_mcp_can_decide(pid: str, conn: sqlite3.Connection = Conn):
    _check_project(conn, pid)
    return {"mcp_can_decide": bool(conn.execute("SELECT mcp_can_decide FROM project WHERE id = ?",
                                                (pid,)).fetchone()[0])}


@router.put("/mcp-can-decide")
def put_mcp_can_decide(pid: str, body: SetMcpCanDecide, request: Request, conn: sqlite3.Connection = Conn):
    """Whether agents on the control MCP (/mcp) may decide approvals. Off by default. Not reachable through MCP."""
    return set_mcp_can_decide(conn, pid, body.mcp_can_decide, actor_id=request.app.state.actor)


@router.post("/tasks/{tid}/transition")
def task_transition(pid: str, tid: str, body: Transition, request: Request, conn: sqlite3.Connection = Conn):
    _check_project(conn, pid)
    flow = getattr(request.app.state, "flow", None)
    if body.to == "cancelled" and flow:  # the planner of a replan cancels tasks itself; a hand cancel waits
        row = conn.execute("SELECT item_id FROM task WHERE project_id = ? AND id = ?", (pid, tid)).fetchone()
        if row and row["item_id"]:
            flow.refuse_during_replan(conn, pid, f"cancel {tid}", {row["item_id"]})
    return tasks.transition(conn, request.app.state.bus, pid, tid, body.to, actor_id=request.app.state.actor,
                            note=body.note)


def install(app: FastAPI) -> None:
    """Add the gate routes and the GateError handler to the app."""

    @app.exception_handler(GateError)
    async def _gate_error(_: Request, e: GateError):
        return JSONResponse({"error": {"code": e.code, "message": e.message, "details": getattr(e, "files", [])}},
                            status_code=e.status)

    app.include_router(router)
