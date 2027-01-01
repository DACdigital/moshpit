"""The routes of the reviews of the crew: a person starts one, lists them, reads one and decides its proposals.

moshpit counts first. With too few done tasks no run starts. One review runs in a project at a time: there is one
writer, and a crew review and an agent's review would read the same work.
"""

import asyncio
import contextlib
import sqlite3
from typing import Iterator, Literal

from fastapi import APIRouter, Depends, FastAPI, Path, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from moshpit import appraisal_crew, appraisal_decide, appraisal_numbers, appraisal_report, appraisal_store
from moshpit import appraisal_writer, audit, db, run_time, stops, time_api
from moshpit.fs_routes import refuse_unless_operator_ui
from moshpit.gates.errors import GateError
from moshpit.runs.manager import RunManager

MIN_TASKS = 5  # done tasks in the period, of the agent or of the crew

router = APIRouter(prefix="/v1/projects/{pid}/appraisals")


def _conn(request: Request) -> Iterator[sqlite3.Connection]:
    c = db.connect(request.app.state.db_path)
    try:
        yield c
    finally:
        c.close()


Conn = Depends(_conn)


class Start(BaseModel):
    subject: str  # "crew" or an agent id
    period: Literal["7d", "30d", "since", "all"]


class Decide(BaseModel):
    action: Literal["accept", "reject"]
    text: str | None = None  # the person's change of the proposed text


def _settle(c: sqlite3.Connection, mgr: RunManager, pid: str) -> None:
    """A review whose run has ended without a report has failed. A queued run is still to come."""
    for row in appraisal_store.running(c, pid):
        if row["run_id"] and not mgr.pending(pid, row["run_id"]):  # without an id it is being started
            appraisal_store.end(c, pid, row["id"], "failed")
    c.commit()


def _project(c: sqlite3.Connection, pid: str) -> None:
    if not c.execute("SELECT 1 FROM project WHERE id = ?", (pid,)).fetchone():
        raise GateError(404, "PROJECT_NOT_FOUND", f"project '{pid}' not found")


def _subject(c: sqlite3.Connection, pid: str, subject: str) -> None:
    if subject == "crew":
        return
    row = c.execute("SELECT role_id FROM agent WHERE project_id = ? AND id = ?", (pid, subject)).fetchone()
    if not row:
        raise GateError(404, "AGENT_NOT_FOUND", f"agent '{subject}' not found")
    if row["role_id"] == appraisal_writer.ROLE:
        raise GateError(422, "REVIEW_OF_WRITER", "the review writer is not reviewed")


def _since(c: sqlite3.Connection, pid: str, subject: str, period: str, now: int) -> int | None:
    if period == "since":
        row = c.execute("SELECT until FROM appraisal WHERE project_id = ? AND subject = ? AND state = 'done'"
                        " ORDER BY rowid DESC LIMIT 1", (pid, subject)).fetchone()
        return row["until"] if row else None
    return now - time_api.PERIODS[period] if period in time_api.PERIODS else None


def _refuse_second(c: sqlite3.Connection, pid: str) -> None:
    if rows := appraisal_store.running(c, pid):
        row = rows[0]
        who = "the whole crew" if row["subject"] == "crew" else f"agent {row['subject']}"
        raise GateError(409, "REVIEW_RUNNING", f"a review is running: of {who} ({row['id']}); wait for it or stop its run")


@router.post("", status_code=201, dependencies=[Depends(stops.person_request)])  # a person starts the writer
async def start(pid: str, body: Start, request: Request, c: sqlite3.Connection = Conn) -> dict:
    mgr, actor = request.app.state.runs, request.app.state.actor
    _project(c, pid)
    _subject(c, pid, body.subject)
    _settle(c, mgr, pid)
    _refuse_second(c, pid)
    db_path = request.app.state.db_path
    # the counting, git and the lock waits run beside the event loop, so the server answers meanwhile
    since, until, numbers, handed = await asyncio.to_thread(_count, db_path, pid, body)
    counted = [f["tasks_done"] for a, f in numbers["now"]["agents"].items() if body.subject in ("crew", a)]
    row = (pid, body.subject, body.period, since, until)
    if sum(counted) < MIN_TASKS:
        db.begin_write(c)
        aid = appraisal_store.add(c, *row, "too_few", actor, numbers)
        c.commit()
        return appraisal_store.get(c, pid, aid) or {}
    writer = await asyncio.to_thread(_writer, db_path, pid, actor)
    db.begin_write(c)
    _refuse_second(c, pid)
    entries = [{**e, "text": appraisal_report.excerpt(e["text"])} for e in handed.evidence.values()]
    aid = appraisal_store.add(c, *row, "running", actor, numbers,
                              {"entries": entries, "agents": sorted(handed.agents), "lead": handed.lead,
                               **appraisal_decide.at_start(c, pid, handed.agents)})
    audit.record(c, pid, "asked for a review", "appraisal", aid, {"subject": body.subject, "period": body.period},
                 actor_id=actor)
    c.commit()
    what = "the whole crew" if body.subject == "crew" else f"agent {body.subject}"

    def bind(run_id: str) -> None:  # before the run can start: a report is taken from this run only
        appraisal_store.set_run(c, pid, aid, run_id)
        c.commit()

    try:
        await mgr.start_phase_run(pid, writer, f"Write the review of {what}, then call moshpit_review_write once."
                                  f"\n\n{handed.text}", actor, on_run_id=bind)
    except BaseException:
        appraisal_store.end(c, pid, aid, "failed")
        c.commit()
        raise
    return appraisal_store.get(c, pid, aid) or {}


def _count(db_path: str, pid: str, body: Start) -> tuple[int | None, int, dict, appraisal_report.Handed]:
    """The period, the numbers of the subject and what the writer is handed. A connection of its own: it runs in a
    thread."""
    with contextlib.closing(db.connect(db_path)) as c:
        until = run_time.seconds(db.now()) + 1  # what happens in this second counts
        since = _since(c, pid, body.subject, body.period, until)
        numbers = appraisal_numbers.numbers(c, pid, since, until)
        evidence = appraisal_numbers.evidence(c, pid, since, until)
        lead = c.execute("SELECT a.id FROM agent a JOIN project p ON p.id = a.project_id AND p.lead_role = a.role_id"
                         " WHERE p.id = ? ORDER BY a.def_status != 'active', a.id", (pid,)).fetchone()
    handed = appraisal_report.data_block(numbers, evidence, body.subject, lead=lead["id"] if lead else None)
    if body.subject != "crew":
        numbers = {k: None if p is None else appraisal_report.of(p, body.subject) for k, p in numbers.items()}
    return since, until, numbers, handed


def _writer(db_path: str, pid: str, actor: str) -> str:
    with contextlib.closing(db.connect(db_path)) as c:
        return appraisal_crew.ensure_writer(c, pid, actor)


@router.get("")
async def history(pid: str, request: Request, c: sqlite3.Connection = Conn) -> dict:
    _project(c, pid)
    _settle(c, request.app.state.runs, pid)
    return {"items": appraisal_store.history(c, pid), "suggestions": appraisal_numbers.suggestions(c, pid)}


@router.get("/{aid}")
async def one(pid: str, aid: str, request: Request, c: sqlite3.Connection = Conn) -> dict:
    _project(c, pid)
    _settle(c, request.app.state.runs, pid)
    if found := appraisal_store.get(c, pid, aid):
        # the last change is computed when the review is read, and only a done review answers one
        found["last_change"] = appraisal_numbers.last_change(c, pid, found) if found["state"] == "done" else None
        return found
    raise GateError(404, "REVIEW_NOT_FOUND", f"review '{aid}' not found")


@router.post("/{aid}/proposals/{section}/{item}", response_model=None)
def decide(pid: str, aid: str, section: Literal["problems", "great"], body: Decide, request: Request,
           item: int = Path(ge=0, le=db.INT64_MAX), c: sqlite3.Connection = Conn) -> dict | JSONResponse:
    """A person's click in the view. No MCP tool reaches it, and a request from anything but the moshpit page is
    refused. `item` is a 0-based index bound into `AND p.item = ?`, and sqlite binds an int as int64: one past either
    edge raises OverflowError, so the Path bound turns both ends into the usual 422."""
    if refused := refuse_unless_operator_ui(request):
        return refused
    state = request.app.state
    appraisal_decide.decide(c, state.bus, pid, aid, section, item, body.action == "accept", body.text, state.actor,
                            state.runs.data_dir)
    return appraisal_store.get(c, pid, aid) or {}


def install(app: FastAPI) -> None:
    c = db.connect(app.state.db_path)
    try:
        appraisal_store.sweep(c)
    finally:
        c.close()
    app.include_router(router)
