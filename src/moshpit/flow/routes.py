"""API routes of the project flow under /v1/projects/{pid}. Errors use GateError and its envelope."""

import os
import re
import sqlite3
from dataclasses import asdict
from typing import BinaryIO, Iterator, Literal

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field, StrictBool
from starlette.types import Receive, Scope, Send

from moshpit import audit, db, notes, stops
from moshpit.flow import (acceptance, autopilot, chat_delivery, chat_view, design, directions, discovery, future, github_main,
                          go_ahead, lead_chat, plan, session_import, sources)
from moshpit.flow import evidence as task_evidence
from moshpit.flow import known_red
from moshpit.flow import picture_store
from moshpit.flow import next_action as next_mod
from moshpit.flow.gitio import REPO_LOCK, commit_paths, restore_file
from moshpit.flow.mockup_server import PAGE_CSP
from moshpit.flow.service import FlowService
from moshpit.fs_routes import refuse_unless_computer, refuse_unless_moshpit_page, refuse_unless_operator_ui
from moshpit.gates import tasks
from moshpit.gates.errors import GateError
from moshpit.privacy import scrub_paths

router = APIRouter(prefix="/v1/projects/{pid}")
PERSON = [Depends(stops.person_request)]  # the routes where a person starts, sends or assigns work
STREAM_CHUNK = 256 * 1024


class ChatMessage(BaseModel):
    text: str = Field(min_length=1, max_length=20_000)
    to: Literal["analyst", "architect", "both"] | None = None
    replaces: str | None = Field(None, max_length=200)  # the chat item this one is sent again for


class ImportSessions(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=session_import.MAX_IDS)


class LeadMessage(BaseModel):
    text: str = Field(min_length=1, max_length=lead_chat.MAX_TEXT, pattern=r"\S")  # not only blanks


class NewSource(BaseModel):
    kind: str = Field(min_length=1, max_length=40)
    ref: str = Field(default="", max_length=sources.MAX_REF)
    note: str = Field(default="", max_length=sources.MAX_NOTE)
    text: str | None = Field(default=None, max_length=sources.MAX_CONTENT)
    fetch: bool = True


class PastedLinks(BaseModel):
    text: str = Field(min_length=1, max_length=100_000)
    note: str = Field(default="", max_length=sources.MAX_NOTE)
    fetch: bool = True


class AskAdvisor(BaseModel):
    note: str = Field(default="", max_length=2000)


class Override(BaseModel):
    answer: str = Field(min_length=1, max_length=2000)
    note: str = Field(default="", max_length=500)


class SectionEdit(BaseModel):
    text: str | None = None
    complete: bool | None = None


class NewComment(BaseModel):
    screen: str
    x: float
    y: float
    text: str = Field(min_length=1)
    version: int | None = None


class CommentStatus(BaseModel):
    status: Literal["open", "done", "wontfix"]


class ChangeRequest(BaseModel):
    note: str | None = None


class ApproveDesign(BaseModel):
    version: int | None = None


class SetAfter(BaseModel):
    after: list[str] = Field(default_factory=list, max_length=50)


class MarkDone(BaseModel):
    note: str = Field(min_length=1, max_length=4000)


class Assign(BaseModel):
    agent_id: str | None = None


class GoAhead(BaseModel):
    on: StrictBool


def _conn(request: Request) -> Iterator[sqlite3.Connection]:
    c = db.connect(request.app.state.db_path)
    try:
        yield c
    finally:
        c.close()


Conn = Depends(_conn)


def _flow(request: Request) -> FlowService:
    return request.app.state.flow


def _proj(request: Request, c, pid: str) -> dict:
    return _flow(request).project(c, pid)


# Discovery ----------------------------------------------------------------------------------

@router.get("/discovery")
def get_discovery(pid: str, request: Request, c: sqlite3.Connection = Conn):
    return _flow(request).discovery_view(c, pid)


@router.get("/inbox")
def inbox(pid: str, request: Request, c: sqlite3.Connection = Conn):
    """The PO inbox: business questions and advisor proposals (open first), and the decisions file."""
    _proj(request, c, pid)
    return _flow(request).inbox(c, pid)


@router.get("/advisor")
def advisor_state(pid: str, request: Request, c: sqlite3.Connection = Conn):
    """The live advisor run, the triggers that fired and the proposals."""
    _proj(request, c, pid)
    return _flow(request).advisor_view(c, pid)


@router.post("/advisor", status_code=201, dependencies=PERSON)
async def ask_advisor(pid: str, body: AskAdvisor, request: Request):
    """Ask the advisor to look now."""
    return await _flow(request).run_advisor(pid, body.note.strip() or None)


@router.get("/spec-review")
def spec_review(pid: str, request: Request, c: sqlite3.Connection = Conn):
    """All open spec gates with their diffs, to decide in one sitting (each still its own decision)."""
    p = _proj(request, c, pid)
    return {"items": plan.spec_review(c, pid, p["repo_path"])}


@router.get("/decisions")
def decisions(pid: str, request: Request, c: sqlite3.Connection = Conn):
    p = _proj(request, c, pid)
    return {"items": _flow(request).decisions_view(c, pid, p["repo_path"])}


@router.post("/decisions/{did}/override", status_code=201)
def override_decision(pid: str, did: str, body: Override, request: Request, c: sqlite3.Connection = Conn):
    """The PO replaces an answer; the old one stays in the file, marked replaced."""
    _proj(request, c, pid)
    return _flow(request).override_decision(c, pid, did, body.answer, body.note)


@router.get("/discovery/sessions")
def list_sessions(pid: str, request: Request, c: sqlite3.Connection = Conn):
    """The person's Claude Code sessions of this project that can be imported: metadata only, never content.
    Errors: FOREIGN_HOST, FOREIGN_ORIGIN (the request does not come from moshpit's own page)."""
    refused = refuse_unless_operator_ui(request)
    if refused:
        return refused
    p = _proj(request, c, pid)
    return {"items": [asdict(s) for s in session_import.listed_sessions(c, p)]}


@router.post("/discovery/sessions/import", status_code=202, dependencies=PERSON)
async def import_sessions(pid: str, body: ImportSessions, request: Request):
    """Import the picked sessions, one note each, in the background.
    Errors: FOREIGN_HOST, FOREIGN_ORIGIN, SESSION_NOT_FOUND, SESSION_OTHER_PROJECT, ANALYST_BUSY, IMPORT_RUNNING."""
    refused = refuse_unless_operator_ui(request)
    if refused:
        return refused
    return {"items": await session_import.start(_flow(request), pid, body.ids)}


@router.get("/discovery/sessions/import")
def import_progress(pid: str, request: Request, c: sqlite3.Connection = Conn):
    """How far the last import is: per session waiting, running, done or failed with the reason."""
    refused = refuse_unless_operator_ui(request)
    if refused:
        return refused
    _proj(request, c, pid)
    return {"items": session_import.progress(_flow(request), pid)}


@router.get("/discovery/sources")
def list_sources(pid: str, request: Request, c: sqlite3.Connection = Conn):
    """Sources with status (pending, fetched, failed), who added them and when they were fetched."""
    p = _proj(request, c, pid)
    return {"items": sources.list_sources(p["repo_path"]), "kinds": list(sources.kinds(p["repo_path"]).values())}


@router.get("/discovery/sources/{sid}")
def get_source(pid: str, sid: str, request: Request, c: sqlite3.Connection = Conn):
    """One source with its snapshot. The content is untrusted data."""
    p = _proj(request, c, pid)
    meta, body = sources.read(p["repo_path"], sid)
    return {**meta, "content": body}


@router.post("/discovery/sources", status_code=201, dependencies=PERSON)
async def add_source(pid: str, body: NewSource, request: Request):
    """Add one link of a given kind, or free text. Links are fetched by the source fetcher
    right away unless `fetch` is false."""
    flow = _flow(request)
    info = flow.add_source(pid, body.kind, body.ref, body.note, body.text if body.kind == "text" else None)
    out = {"source": info, "fetch": None}
    if info["status"] == "pending" and body.fetch:
        out.update(await flow.fetch_saved(pid))
    return out


@router.post("/discovery/sources/links", status_code=201, dependencies=PERSON)
async def add_links(pid: str, body: PastedLinks, request: Request):
    """Paste any number of links (one per line, a list, or prose). Each becomes a pending source with its kind
    guessed from the host; unknown hosts are `link` and the fetcher works out how to read them. Links already
    in the project are skipped. One fetcher run reads them all."""
    flow = _flow(request)
    out = flow.add_links(pid, body.text, body.note)
    out["fetch"] = None
    if out["added"] and body.fetch:
        out.update(await flow.fetch_saved(pid))
    return out


@router.post("/discovery/sources/fetch", status_code=202, dependencies=PERSON)
async def fetch_sources(pid: str, request: Request):
    """Start the source fetcher on every pending source."""
    return await _flow(request).fetch_sources(pid)


@router.post("/discovery/sources/{sid}/retry", status_code=202, dependencies=PERSON)
async def retry_source(pid: str, sid: str, request: Request):
    flow = _flow(request)
    with flow.conn() as c:
        p = flow.project(c, pid)
        sources.retry(p, sid)
        audit.record(c, pid, "retried discovery source", "source", sid, {}, actor_id=request.app.state.actor)
        c.commit()
    return await flow.fetch_sources(pid)


@router.put("/discovery/sections/{key}")
def edit_section(pid: str, key: str, body: SectionEdit, request: Request, c: sqlite3.Connection = Conn):
    """The human edits a section of the brief or the architecture, or overrides its completeness flag."""
    p = _proj(request, c, pid)
    db.begin_write(c)  # not between a signer's check of the text and the signature
    doc = discovery.update_section(c, request.app.state.bus, p, key, body.text, body.complete,
                                   actor_type="human", actor_id=request.app.state.actor)
    # the page adds it to what the person will sign. From the text they sent, not from the file: another writer's text
    # that lands right after this save is not theirs
    typed = {key: scrub_paths(body.text.strip())} if body.text else {}
    return doc | {"fingerprint": discovery.print_of(typed)}


@router.post("/discovery/material", status_code=201, dependencies=PERSON)
async def upload_material(pid: str, filename: str, request: Request):
    """Raw request body is the file. `filename` is cleaned to a safe base name; the size is limited."""
    flow = _flow(request)
    limit = discovery.MAX_ATTACHMENT
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise GateError(413, "FILE_TOO_LARGE", f"attachments are limited to {limit // (1024 * 1024)} MB")
    chunks, size = [], 0
    async for ch in request.stream():
        size += len(ch)
        if size > limit:
            raise GateError(413, "FILE_TOO_LARGE", f"attachments are limited to {limit // (1024 * 1024)} MB")
        chunks.append(ch)
    with flow.conn() as c:
        p = flow.project(c, pid)
        data = b"".join(chunks)
        with REPO_LOCK:  # write and commit are one step
            info = discovery.save_material(p, filename, data)
            try:
                commit_paths(p["repo_path"], [info["path"]], f"Add discovery material: {info['name']}", force=True)
            except Exception:
                restore_file(p["repo_path"], info["path"], None)  # no later commit takes it, so do not leave it
                raise
        audit.record(c, pid, "attached material", "discovery", info["name"], {"size": info["size"]},
                     actor_id=request.app.state.actor)
        c.commit()
    discovery.publish(request.app.state.bus, pid, "discovery", event="material", name=info["name"])
    try:  # an upload is a source too, so the brief can cite it
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    content = (f"Uploaded file {info['path']}.\n\n{text}" if text is not None
               else f"Uploaded file {info['path']} (binary, {info['size']} bytes). Read it with Read.")
    info["source"] = sources.add(p, "upload", info["name"], "", added_by=request.app.state.actor, content=content)["id"]
    await flow.attached(pid, info)
    return info


@router.get("/discovery/messages")
def discovery_messages(pid: str, request: Request, c: sqlite3.Connection = Conn):
    """The Discovery chat: human messages and what the analyst and the architect said or asked. New items also arrive on /events."""
    _proj(request, c, pid)
    return _flow(request).chat(c, pid)


@router.post("/discovery/messages", status_code=202, dependencies=PERSON)
async def post_discovery_message(pid: str, body: ChatMessage, request: Request):
    return await _flow(request).discovery_message(pid, body.text, body.to, body.replaces, person=True)


# Chat with the lead -----------------------------------------------------------------------------

@router.get("/chat/messages")
async def chat_messages(pid: str, request: Request):
    """The newest messages of the chat between the person and the lead, oldest first. `lead`: one runs or waits for
    a place."""
    flow = _flow(request)
    with flow.conn() as c:
        _proj(request, c, pid)
        items = chat_view.put_on(c, pid, lead_chat.newest(c, pid))
    return {"items": items, "lead": chat_delivery.lead_coming(flow, pid)}  # on the event loop: the manager's lists


@router.post("/chat/messages", status_code=201)
def post_chat_message(pid: str, body: LeadMessage, request: Request, c: sqlite3.Connection = Conn):
    """Save what the person wrote to the lead, then give it to the lead in the background."""
    _proj(request, c, pid)
    message = lead_chat.send(c, pid, body.text, _flow(request).actor)
    c.commit()
    _flow(request).kick_chat(pid)
    return {**message, "cards": []}  # the shape of a read; a new message has no card


# Where next? ------------------------------------------------------------------------------------

class WhereNext(BaseModel):
    wish: str | None = Field(default=None, max_length=directions.MAX_WISH)


@router.get("/directions")
def get_directions(pid: str, request: Request, c: sqlite3.Connection = Conn):
    _proj(request, c, pid)
    return directions.view(c, pid)


@router.post("/directions", status_code=202, dependencies=PERSON)
async def ask_directions(pid: str, body: WhereNext, request: Request, c: sqlite3.Connection = Conn):
    """Ask the lead "where next?", or to split `wish` into milestones. Not an MCP tool."""
    flow = _flow(request)
    asked, message = directions.ask(c, _proj(request, c, pid), body.wish, actor_id=request.app.state.actor)
    flow.ask_lead_where_next(pid, message, asked)
    return {"request": asked}


# Discovery checks -------------------------------------------------------------------------------

@router.get("/discovery/checks")
def discovery_checks(pid: str, request: Request, c: sqlite3.Connection = Conn):
    return discovery.run_checks(c, _proj(request, c, pid))


@router.post("/discovery/sign", status_code=201)
def sign_discovery(pid: str, request: Request, c: sqlite3.Connection = Conn):
    """Raise the phase exit gate of Discovery. It is decided like any approval."""
    return _flow(request).sign_discovery(c, pid)


class SendBack(BaseModel):
    note: str = Field(min_length=1, max_length=4000)


@router.post("/discovery/send-back", status_code=201)
def send_back_discovery(pid: str, body: SendBack, request: Request, c: sqlite3.Connection = Conn):
    """Send Discovery back to fix: resets ready, challenge and verdict and sends the note to both roles."""
    return _flow(request).send_back_discovery(c, pid, body.note)


@router.get("/next")
def next_action(pid: str, request: Request, c: sqlite3.Connection = Conn):
    """Your move: the one thing the human should do next in this project."""
    p = _proj(request, c, pid)
    out = next_mod.compute(c, pid, request.app.state.runs, merge_on_github=_flow(request).merge_on_github)
    return out | {"github_main": github_main.ahead(c, p)}


@router.post("/github-main/look")
async def look_at_github(pid: str, request: Request):
    """Look at GitHub's main now and answer with the result. It starts no work, so it does not lift a stop."""
    if refused := refuse_unless_operator_ui(request):
        return refused
    return await _flow(request).look_at_github_now(pid)


# Design -------------------------------------------------------------------------------------

@router.post("/design/start", status_code=201, dependencies=PERSON)
async def start_design(pid: str, request: Request):
    flow = _flow(request)
    async with autopilot.lock(flow, pid):
        return await flow.start_design(pid)


@router.get("/design")
def get_design(pid: str, request: Request, c: sqlite3.Connection = Conn):
    return {**design.get_design(c, _proj(request, c, pid)),
            "start_refused": _flow(request).design_start_refused(c, pid),
            "open": design.is_open(c, pid), "round": _flow(request).design_of_round(c, pid)}


@router.get("/design/v{version}/{name}")
def design_file(pid: str, version: int, name: str, request: Request, c: sqlite3.Connection = Conn):
    p = _proj(request, c, pid)
    content = design.read_asset(p, version, name)
    headers = {"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"}
    if name.endswith(".html"):  # mockups are untrusted: no network, no access to this origin
        headers["Content-Security-Policy"] = PAGE_CSP
    return Response(content, media_type="text/html" if name.endswith(".html") else "image/png", headers=headers)


@router.post("/design/v{version}/render")
def render_design(pid: str, version: int, request: Request, c: sqlite3.Connection = Conn):
    return design.rerender(c, request.app.state.bus, _proj(request, c, pid), version, actor_id=request.app.state.actor)


@router.get("/design/comments")
def list_comments(pid: str, request: Request, version: int | None = Query(None, ge=0, le=db.INT64_MAX),
                  status: str | None = None, c: sqlite3.Connection = Conn):
    """`version` is bound into `AND version = ?`, and sqlite binds an int as int64: one past either edge raises
    OverflowError and the list answers 500. The Query bound turns it into the usual 422. 0 reads as no filter."""
    _proj(request, c, pid)
    return {"items": design.list_comments(c, pid, version, status)}


@router.post("/design/comments", status_code=201)
def add_comment(pid: str, body: NewComment, request: Request, c: sqlite3.Connection = Conn):
    """A pin. x and y are percent (0 to 100) of the screenshot."""
    return design.add_comment(c, request.app.state.bus, _proj(request, c, pid), screen=body.screen, x=body.x, y=body.y,
                              text=body.text, author=request.app.state.actor, version=body.version)


@router.patch("/design/comments/{uid}")
def patch_comment(pid: str, uid: str, body: CommentStatus, request: Request, c: sqlite3.Connection = Conn):
    _proj(request, c, pid)
    return design.set_comment_status(c, request.app.state.bus, pid, uid, body.status, request.app.state.actor)


@router.post("/design/request-changes", status_code=201, dependencies=PERSON)
async def request_changes(pid: str, request: Request, body: ChangeRequest | None = None):
    """Send the open comments to the designer and start the next version."""
    flow = _flow(request)
    async with autopilot.lock(flow, pid):
        return await flow.request_changes(pid, body.note if body else None)


@router.post("/design/approve", status_code=201)
def approve_design(pid: str, request: Request, body: ApproveDesign | None = None, c: sqlite3.Connection = Conn):
    """Raise the phase exit gate of Design for a version (default: the latest)."""
    out = _flow(request).approve_design(c, pid, body.version if body else None)
    if out["outcome"] != "denied":  # a gate is raised: both design steps are answered
        autopilot.clear(c, pid, "design")
        autopilot.clear(c, pid, "design_gate")
        c.commit()
    return out


# Build --------------------------------------------------------------------------------------

class PlanNote(BaseModel):
    note: str | None = Field(default=None, max_length=8000)
    note_ids: list[str] = Field(default=[], max_length=100)  # feedback notes to take in
    milestone: str | None = Field(default=None, max_length=40)  # a kept one to plan now ("Plan this now")


@router.post("/planning/start", status_code=201, dependencies=PERSON)
async def start_planning(pid: str, request: Request, body: PlanNote | None = None):
    """Start the planner. A replan passes the PO's note; the planner gets the full context either way. Feedback notes
    in `note_ids` go with it and are marked taken once it started; only moshpit's own page may send them. Text typed on that page is
    saved as a note too: the person's own request. From elsewhere it only goes to the planner.
    `milestone` lets the planner fill that kept milestone; a start from the page with its own text or notes and
    without it takes that back."""
    flow = _flow(request)
    note, ids = (body.note, list(dict.fromkeys(body.note_ids))) if body else (None, [])
    refused = refuse_unless_moshpit_page(request)
    milestone = body.milestone if body else None
    if (ids or milestone) and refused:
        return refused
    typed = (note or "").strip()
    typed_id = db.new_uid() if typed and not refused else None
    async with autopilot.lock(flow, pid):
        if ids:
            with flow.conn() as c:
                note = notes.planning_text(c, pid, ids, note or "")
        if ids or typed_id:
            note = f"{note}\n\n{notes.source_line(typed_id)}"
        async with flow.noted(pid, note):
            run = await flow.start_planning(pid, note=note, to_open=True,
                                            kept=None if refused else milestone or ("" if typed or ids else None))
        started = run.get("status") != "failed"  # a start that did not start took nothing: the words wait for the next try
        with flow.conn() as c:
            if started:
                if typed_id:
                    notes.add(c, pid, typed, f"/p/{pid}", flow.actor, typed_id)
                    ids.append(typed_id)
                notes.take(c, pid, ids, run["id"], flow.actor)
            autopilot.clear(c, pid, "planning")  # a person took the step again
            c.commit()
        return run


@router.put("/roadmap/{kind}/{target}/after")
def set_after(pid: str, kind: Literal["milestone", "item"], target: str, body: SetAfter, request: Request,
              c: sqlite3.Connection = Conn):
    """Tasks of this milestone or item start only after the named items are done (a review gate)."""
    flow = _flow(request)

    def guard(conn: sqlite3.Connection, items: set[str]) -> None:  # runs under the write lock, so no replan slips in
        flow.refuse_during_replan(conn, pid, f"set after of {kind} {target}", items)
    return plan.set_after(c, _proj(request, c, pid), kind, target, body.after, actor_id=request.app.state.actor, guard=guard)


@router.post("/roadmap/future", status_code=201, dependencies=PERSON)
def add_future(pid: str, body: future.Future, request: Request, c: sqlite3.Connection = Conn):
    """Keep a milestone for later: a name, a goal and rough features. Not an MCP tool."""
    return future.add(c, _flow(request).bus, _proj(request, c, pid), body, actor_id=request.app.state.actor)


@router.put("/roadmap/future/{mid}", dependencies=PERSON)
def edit_future(pid: str, mid: str, body: future.Future, request: Request, c: sqlite3.Connection = Conn):
    return future.edit(c, _flow(request).bus, _proj(request, c, pid), mid, body, actor_id=request.app.state.actor)


@router.delete("/roadmap/future/{mid}", dependencies=PERSON)
def remove_future(pid: str, mid: str, request: Request, c: sqlite3.Connection = Conn):
    return future.remove(c, _flow(request).bus, _proj(request, c, pid), mid, actor_id=request.app.state.actor)


@router.put("/roadmap/future/{mid}/go-ahead", dependencies=PERSON)
def give_go_ahead(pid: str, mid: str, body: GoAhead, request: Request, c: sqlite3.Connection = Conn):
    """A person lets the lead start a kept milestone, or takes that back. The moshpit page only, not an MCP tool."""
    if refused := refuse_unless_operator_ui(request):
        return refused
    flow = _flow(request)
    done = go_ahead.set_go_ahead(c, flow.bus, _proj(request, c, pid), mid, body.on, actor_id=request.app.state.actor)
    flow.kick_go_ahead(pid)
    return done


@router.post("/roadmap/future/{mid}/start", status_code=201, dependencies=PERSON)
async def start_future(pid: str, mid: str, request: Request):
    """A person's go-ahead: the round of a kept milestone starts. Not an MCP tool."""
    return await _flow(request).start_milestone(pid, mid)


@router.get("/round")
def get_round(pid: str, request: Request, c: sqlite3.Connection = Conn):
    return {"round": _flow(request).round_view(c, _proj(request, c, pid))}


@router.post("/round/retry", dependencies=PERSON)
async def retry_round(pid: str, request: Request):
    await _flow(request).retry_round(pid)
    return {}


@router.post("/round/drop", dependencies=PERSON)
async def drop_round(pid: str, request: Request):
    await _flow(request).drop_round(pid)
    return {}


@router.post("/roadmap/item/{item}/done", status_code=201)
def mark_item_done(pid: str, item: str, body: MarkDone, request: Request, c: sqlite3.Connection = Conn):
    """A human marks a human_done item done (the measured result or the written waiver). Not an MCP tool."""
    return plan.mark_item_done(c, _proj(request, c, pid)["id"], item, body.note, actor_id=request.app.state.actor)


@router.get("/roadmap")
def get_roadmap(pid: str, request: Request, c: sqlite3.Connection = Conn):
    _proj(request, c, pid)
    return plan.get_roadmap(c, pid)


@router.get("/specs/{item_id}")
def get_spec(pid: str, item_id: str, request: Request, c: sqlite3.Connection = Conn):
    _proj(request, c, pid)
    row = c.execute("SELECT * FROM spec WHERE project_id = ? AND item_id = ?", (pid, item_id)).fetchone()
    if not row:
        raise GateError(404, "SPEC_NOT_FOUND", f"no spec for item '{item_id}'")
    return dict(row)


@router.post("/specs/{item_id}/ask", status_code=201, dependencies=PERSON)
def ask_for_spec(pid: str, item_id: str, request: Request, c: sqlite3.Connection = Conn):
    """Put a draft spec that blocks tasks, with no approval open for it, on the Spec review page."""
    _proj(request, c, pid)
    return plan.ask_for_draft(c, _flow(request).bus, pid, item_id, request.app.state.actor, request.app.state.runs)


@router.post("/build/dispatch", dependencies=PERSON)
async def dispatch(pid: str, request: Request):
    """Assign every ready task to a free agent of its role."""
    return await _flow(request).dispatch(pid)


@router.post("/tasks/{tid}/retry-review", dependencies=PERSON)
async def retry_review(pid: str, tid: str, request: Request):
    """Send a task whose review step failed through the step again. The task id is the only input: any body is
    ignored, and the command that runs is the project's test_command."""
    f = _flow(request)
    return await f.retry_review(pid, tid, by="human", actor_id=f.actor)


@router.post("/tasks/{tid}/restart", dependencies=PERSON)
async def restart_task(pid: str, tid: str, request: Request):
    """Start again a stuck task that no approval, review retry or resume takes on."""
    f = _flow(request)
    return await f.restart_stuck(pid, tid, actor_id=f.actor)


class Reason(BaseModel):
    reason: str = ""


@router.get("/build/dispatcher")
async def dispatcher_status(pid: str, request: Request):
    """The dispatcher panel: state, next pick, waiting tasks with reasons, holds and the last dispatches."""
    d = _flow(request).dispatcher
    await d._refresh_health(pid)  # a local endpoint is checked in a thread, not on the loop
    return d.status(pid)


@router.post("/build/dispatcher/pass", dependencies=PERSON)
async def dispatcher_pass(pid: str, request: Request):
    return await _flow(request).dispatcher.run_pass(pid)


@router.post("/build/dispatcher/pause")
async def dispatcher_pause(pid: str, request: Request, body: Reason):
    f = _flow(request)
    return f.dispatcher.pause(pid, f.actor, body.reason)


@router.post("/build/dispatcher/resume")
async def dispatcher_resume(pid: str, request: Request, body: Reason):
    f = _flow(request)
    return f.dispatcher.resume(pid, f.actor, body.reason)


@router.post("/tasks/{tid}/dispatch-hold")
async def dispatch_hold(pid: str, tid: str, request: Request, body: Reason):
    f = _flow(request)
    return f.dispatcher.hold(pid, tid, f.actor, body.reason)


@router.delete("/tasks/{tid}/dispatch-hold")
async def dispatch_release(pid: str, tid: str, request: Request, body: Reason):
    f = _flow(request)
    return f.dispatcher.release(pid, tid, f.actor, body.reason)


@router.post("/tasks/{tid}/assign", status_code=201, dependencies=PERSON)
async def assign(pid: str, tid: str, request: Request, body: Assign | None = None):
    return await _flow(request).assign(pid, tid, body.agent_id if body else None)


@router.get("/tasks/{tid}/checks")
def task_checks(pid: str, tid: str, request: Request, c: sqlite3.Connection = Conn):
    """Test and eval results, and the reviews, of a task."""
    _proj(request, c, pid)
    tasks.get(c, pid, tid)
    results = [dict(r) for r in c.execute("SELECT * FROM test_result WHERE project_id = ? AND task_id = ? ORDER BY rowid",
                                          (pid, tid))]
    left = known_red.of_results(c, pid)  # a "pass" with red tests a person accepted before says which
    results = [r | {"left_out": left[r["uid"]]} if r["uid"] in left else r for r in results]
    return {"results": results, "reviews": _flow(request).review_of(c, pid, tid)}


@router.post("/tasks/{tid}/checks/run")
async def run_checks(pid: str, tid: str, request: Request):
    """Run the test command (and the eval of the role) in the task worktree now."""
    return await _flow(request).run_checks(pid, tid)


@router.post("/tasks/{tid}/review/start", status_code=201, dependencies=PERSON)
async def start_review(pid: str, tid: str, request: Request):
    return await _flow(request).start_review(pid, tid)


@router.post("/tasks/{tid}/merge-request", status_code=201)
def merge_request(pid: str, tid: str, request: Request, c: sqlite3.Connection = Conn):
    """Raise the merge gate. When it is approved the branch is merged into main by moshpit (local, no push)."""
    return _flow(request).ask_merge(c, pid, tid)


@router.post("/tasks/{tid}/merge/try-again", dependencies=PERSON)
def try_merge_again(pid: str, tid: str, request: Request, c: sqlite3.Connection = Conn):
    """Try a stopped merge on GitHub again. Only a person at this computer: it can lead to a merge."""
    if refused := refuse_unless_computer(request):
        return refused
    return _flow(request).try_merge_again(c, pid, tid)


@router.post("/tasks/{tid}/merge")
def merge_now(pid: str, tid: str, request: Request, c: sqlite3.Connection = Conn):
    """Merge after the merge gate is approved. Normally done by moshpit at approval; use this to retry."""
    flow = _flow(request)
    if flow.github_stopped(c, pid, tid):  # a merge on GitHub that stopped: the same as "Try again"
        return refused if (refused := refuse_unless_computer(request)) else flow.try_merge_again(c, pid, tid)
    return flow.merge(c, pid, tid)


@router.get("/acceptance")
def acceptance_list(pid: str, request: Request, c: sqlite3.Connection = Conn):
    """Outcome review. {enabled, items: [{item_id, status, uncovered, no_criteria, totals, warning,
    test_task_id, test_task_status}]}.
    status: writing | review | approved | skipped. totals: {pass, fail, not_run}, counted over the scenarios."""
    p = _proj(request, c, pid)
    data_dir = request.app.state.runs.data_dir
    items = [acceptance.item_view(c, data_dir, pid, r["item_id"]) for r in
             c.execute("SELECT item_id FROM scenario_set WHERE project_id = ? ORDER BY item_id", (pid,))]
    return {"enabled": acceptance.settings(p)["on"],
            "items": [{k: i[k] for k in ("item_id", "status", "uncovered", "no_criteria", "totals", "warning",
                                        "test_task_id", "test_task_status")} for i in items]}


@router.get("/acceptance/items/{item}")
def acceptance_item(pid: str, item: str, request: Request, c: sqlite3.Connection = Conn):
    """The scenarios of an item and the latest result of each.
    {item_id, status ("none" when there is no set), path, uncovered: [criterion numbers with no scenario], no_criteria,
     note, approval_id, test_task_id, test_task_status, totals: {pass, fail, not_run},
     scenarios: [{id, title, covers: [criterion numbers], given, when, then,
                  status: "pass" | "fail" | "not-run", run, ran_at, message, task_id,
                  evidence: {screenshot: [url], video: [url], trace: [url]}}]}
    Evidence urls are served by GET /v1/projects/{pid}/evidence/{item}/{scenario}/{run}/{file}."""
    _proj(request, c, pid)
    return acceptance.item_view(c, request.app.state.runs.data_dir, pid, item)


@router.get("/acceptance/tasks/{tid}")
def acceptance_task(pid: str, tid: str, request: Request, c: sqlite3.Connection = Conn):
    """Same as the item view, for one task: {task: {id, title, status, role_id, item_id}, done_summary, evidence, ...item
    view}, where each scenario shows only runs made for this task (not-run when there is none). `evidence` is what the
    builder said it ran, checked against the run log, or null."""
    project = _proj(request, c, pid)
    t = tasks.get(c, pid, tid)
    view = acceptance.item_view(c, request.app.state.runs.data_dir, pid, t["item_id"], tid) if t["item_id"] else {
        "item_id": None, "status": "none", "scenarios": [], "uncovered": [], "totals": {"pass": 0, "fail": 0, "not_run": 0}}
    return {"task": {k: t[k] for k in ("id", "title", "status", "role_id", "item_id")},
            "done_summary": acceptance.done_summary(c, pid, tid), "evidence": task_evidence.view(c, project, t), **view}


class Waive(BaseModel):
    note: str = Field(min_length=1, max_length=2000)


@router.post("/acceptance/items/{item}/waive", status_code=201)
def acceptance_waive(pid: str, item: str, body: Waive, request: Request, c: sqlite3.Connection = Conn):
    """The PO waives the acceptance check of an item, with a note (required). Sets the set to `waived`, records a PO
    decision "Acceptance waived for <item>: <note>" and lets the builder tasks waiting for the tests go on.
    Returns {item_id, status: "waived", decision}. Only from moshpit's own UI: a person."""
    if refused := refuse_unless_operator_ui(request):
        return refused
    _proj(request, c, pid)
    return _flow(request).waive_acceptance(c, pid, item, body.note)


class ScenarioWaiver(BaseModel):
    item: str = Field(min_length=1, max_length=20)
    scenarios: list[str] = Field(max_length=acceptance.MAX_SCENARIOS)
    note: str = Field(min_length=1, max_length=2000)
    reason: Literal["broke", "red", "not_run"]  # why the check named them, as the person was shown it


@router.post("/tasks/{tid}/acceptance-waiver", status_code=201)
def acceptance_merge_waiver(pid: str, tid: str, body: ScenarioWaiver, request: Request, c: sqlite3.Connection = Conn):
    """A person lets the named scenarios of an earlier item go for this merge of the task, with a note (required). Only
    what the last refused merge check named, for the commit it ran on; a new commit voids it.
    Returns {item, scenarios, note, head}. Only from moshpit's own UI: a person."""
    if refused := refuse_unless_operator_ui(request):
        return refused
    _proj(request, c, pid)
    return _flow(request).waive_scenarios(c, pid, tid, body.item, body.scenarios, body.note, body.reason)


class ScenarioChange(BaseModel):
    item: str | None = Field(default=None, min_length=1, max_length=20)  # with scenarios; or else files
    scenarios: list[dict] = Field(default=[], max_length=acceptance.MAX_SCENARIOS)
    files: list[str] = Field(default=[], max_length=20)
    reason: str = Field(min_length=1, max_length=2000)
    source: str | None = Field(default=None, max_length=40)
    quote: str | None = Field(default=None, max_length=2000)


@router.post("/tasks/{tid}/scenario-change", status_code=201)
def scenario_change(pid: str, tid: str, body: ScenarioChange, request: Request, c: sqlite3.Connection = Conn):
    """A person orders that scenarios of an earlier item, or test files of the project, change with this task. Only from
    moshpit's own UI."""
    if refused := refuse_unless_operator_ui(request):
        return refused
    _proj(request, c, pid)
    return _flow(request).order_scenario_change(c, pid, tid, body.item, body.scenarios, body.reason, body.source, body.quote,
                                              files=body.files)


@router.post("/scenario-changes/{change_id}/withdraw")
def withdraw_scenario_change(pid: str, change_id: str, request: Request, c: sqlite3.Connection = Conn):
    """A person takes back an ordered change that is not merged. Only from moshpit's own UI."""
    if refused := refuse_unless_operator_ui(request):
        return refused
    _proj(request, c, pid)
    return _flow(request).withdraw_scenario_change(c, pid, change_id)


@router.post("/acceptance/items/{item}/retry", status_code=202, dependencies=PERSON)
async def acceptance_retry(pid: str, item: str, request: Request, c: sqlite3.Connection = Conn):
    """A person starts the po-agent again on an item whose scenarios are not being written. Only from moshpit's own
    UI. Returns {item_id}. Errors: NOT_WAITING, AGENT_BUSY, the code that refused the start (409)."""
    if refused := refuse_unless_operator_ui(request):
        return refused
    _proj(request, c, pid)
    return await _flow(request).retry_scenarios(pid, item)


class _FileStream(StreamingResponse):
    """`length` bytes of an open file from `start`, a chunk at a time. The file is closed when the answer ends, also
    when the client goes away in the middle."""

    def __init__(self, f: BinaryIO, start: int, length: int, **kw):
        os.lseek(f.fileno(), start, os.SEEK_SET)  # nothing is buffered yet, so the first read starts here
        super().__init__(self._chunks(f, length), **kw)
        self._file = f

    @staticmethod
    def _chunks(f: BinaryIO, left: int) -> Iterator[bytes]:
        while left and (chunk := f.read(min(left, STREAM_CHUNK))):
            left -= len(chunk)
            yield chunk

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._file.close()


def _one_range(request: Request, size: int) -> tuple[int, int] | None:
    """The first and last byte that a single `Range: bytes=` header asks for (first > last: nothing of the file is in
    it). None for no header or any other form: then the whole file is the answer."""
    m = re.fullmatch(r"bytes=([0-9]{0,18})-([0-9]{0,18})", request.headers.get("range", ""))
    if not m or m[0] == "bytes=-" or "if-range" in request.headers:  # no validator is sent, so If-Range cannot match
        return None
    if not m[1]:  # the last n bytes
        return max(size - int(m[2]), 0), size - 1
    first, last = int(m[1]), int(m[2] or size)
    return None if m[2] and last < first else (first, min(last, size - 1))


@router.get("/evidence/{item}/{scenario}/{run}/{name}")
def evidence_file(pid: str, item: str, scenario: str, run: str, name: str, request: Request,
                  c: sqlite3.Connection = Conn):
    """One evidence file (screenshot, video or trace) of a scenario run."""
    _proj(request, c, pid)
    f, size, media = acceptance.evidence_file(request.app.state.runs.data_dir, pid, item, scenario, run, name)
    headers = {"Accept-Ranges": "bytes", "X-Content-Type-Options": "nosniff"}
    asked = _one_range(request, size)
    first, last = asked or (0, size - 1)
    if asked and first > last:
        f.close()
        return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{size}"})
    if asked:
        headers["Content-Range"] = f"bytes {first}-{last}/{size}"
    headers["Content-Length"] = str(last - first + 1)
    return _FileStream(f, first, last - first + 1, status_code=206 if asked else 200, media_type=media, headers=headers)


@router.get("/tasks/{tid}/pictures")
def task_pictures(pid: str, tid: str, request: Request, c: sqlite3.Connection = Conn):
    """moshpit's own pictures of the task: the record of the latest result, null without one."""
    _proj(request, c, pid)
    tasks.get(c, pid, tid)
    return picture_store.record(request.app.state.runs.data_dir, pid, tid)


@router.get("/tasks/{tid}/pictures/{name}")
def task_picture(pid: str, tid: str, name: str, request: Request, c: sqlite3.Connection = Conn):
    _proj(request, c, pid)
    tasks.get(c, pid, tid)
    png = picture_store.picture(request.app.state.runs.data_dir, pid, tid, name)
    if png is None:
        raise GateError(404, "PICTURE_NOT_FOUND", "no such picture")
    return Response(png, media_type="image/png", headers={"X-Content-Type-Options": "nosniff"})


def install(app: FastAPI, dispatch_auto: bool = False, **flow_kw) -> FlowService:
    flow = FlowService(app.state.db_path, app.state.bus, lambda: app.state.runs, app.state.actor, **flow_kw)
    app.state.flow = flow
    app.state.runs.flow = flow
    gate = getattr(app.state, "gate_client", None)
    if gate is not None and hasattr(gate, "flow"):
        gate.flow = flow  # lead decisions trigger the same flow effects as human ones
    app.include_router(router)
    app.router.on_startup.append(flow.mark_lead_silent_at_boot)
    app.router.on_startup.append(flow.start_watch)
    app.router.on_startup.append(flow.start_queue_at_boot)  # starts a stopped server left in the queue
    app.router.on_startup.append(flow.tell_lead_of_boot_stuck)  # tasks the restart marked stuck
    app.router.on_startup.append(flow.tell_lead_late_answers)
    app.router.on_startup.append(flow.start_github_timer)
    app.router.on_shutdown.append(flow.stop_github_timer)
    app.router.on_shutdown.append(flow.stop_watch)
    app.router.on_shutdown.append(flow.stop_pushes)
    if dispatch_auto:  # moshpit starts ready tasks by itself
        app.router.on_startup.append(flow.dispatcher.start)
        app.router.on_shutdown.append(flow.dispatcher.stop)
    return flow
