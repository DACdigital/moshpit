"""The operator's routes to review and adopt proposals of commands and settings, and to remove accepted ones. No agent tool or MCP
tool offers them."""

import contextlib
import sqlite3
from collections.abc import Callable

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from moshpit import commands, db
from moshpit.flow import first_tests, testline
from moshpit.flow.discovery import publish
from moshpit.fs_routes import refuse_unless_operator_ui

router = APIRouter(prefix="/v1/projects/{pid}/commands")

# status of a refused change; any other code is a bad request body
_STATUS = {"NO_PROPOSAL": 404, "NOT_ACCEPTED": 404, "PROPOSAL_CHANGED": 409, "PROPOSAL_ADOPTED": 409}


class Remove(BaseModel):
    name: str


class Adopt(BaseModel):
    name: str
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")  # of the proposal text shown; None when the
    # person typed a test command with no proposal to accept (the field alone)
    unasked: bool = False  # the page said that builders then run the command without asking
    line: str | None = None


class Unasked(BaseModel):
    line: str  # the command the operator was shown


def _error(status: int, code: str, message: str, hint: str = "") -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message, "details": [hint] if hint else []}},
                        status_code=status)


def _missing(conn: sqlite3.Connection, pid: str) -> JSONResponse | None:
    if conn.execute("SELECT 1 FROM project WHERE id = ?", (pid,)).fetchone():
        return None
    return _error(404, "PROJECT_NOT_FOUND", f"project '{pid}' not found")


def _typed_test(conn: sqlite3.Connection, pid: str, shown: str | None, line: str, by: str) -> str:
    """The person typed a test command in place of one moshpit found (`shown`), or with none at all: store only.
    Nothing is written to project files, and nothing runs before the adopt that follows."""
    db.begin_write(conn)  # what is read below decides under this write lock, as commit_it does
    pend = next((p for p in commands.pending(conn, pid) if p["name"] == "test"), None)
    if shown is not None and (pend is None or pend["sha256"] != shown):
        raise commands.CommandError("PROPOSAL_CHANGED", "the proposal changed since it was shown",
                                     "reload the project commands and review the new text")
    if pend is not None and pend["reason"] != commands.FOUND:
        # an offer of another source waits: the stand-alone field (no sha256) never saw it, so it is refused; the
        # page that showed the proposal (its sha256) adopts it as it stands, no typed line over a file's
        if shown is None:
            raise commands.CommandError("PROPOSAL_CHANGED", "the proposal changed since it was shown",
                                         "reload the project commands and review the new text")
        return shown
    text = testline.one_line(line, "test")
    if commands.get(conn, pid, "test") is not None:
        raise commands.CommandError("PROPOSAL_ADOPTED", "this command is accepted already", "reload the project commands")
    own = commands.propose(conn, pid, "test", text, None, None, commands.FOUND, actor_type="human", actor_id=by)
    if own is not None:
        return own["sha256"]
    now = next((p for p in commands.pending(conn, pid) if p["name"] == "test"), None)
    if now is not None and now["text"] == text:
        return now["sha256"]  # the typed text is the offer already
    raise commands.CommandError("PROPOSAL_ADOPTED", "this command is accepted already", "reload the project commands")


@router.get("", response_model=None)
def list_commands(pid: str, request: Request) -> dict | JSONResponse:
    """`proposals` wait for the operator; `accepted` are in force (`dropped`: the repository no longer has it);
    `skipped` are repository texts that cannot be a command."""
    refused = refuse_unless_operator_ui(request)
    if refused:
        return refused
    with contextlib.closing(db.connect(request.app.state.db_path)) as conn:
        return _missing(conn, pid) or {"proposals": commands.pending(conn, pid),
                                       "accepted": commands.accepted(conn, pid),
                                       "skipped": commands.skipped(conn, pid)}


def _change(pid: str, name: str, request: Request,
            change: Callable[[sqlite3.Connection], dict]) -> dict | JSONResponse:
    """Guard, change, commit, and tell the open screens and the dispatcher."""
    refused = refuse_unless_operator_ui(request)
    if refused:
        return refused
    with contextlib.closing(db.connect(request.app.state.db_path)) as conn:
        missing = _missing(conn, pid)
        if missing:
            return missing
        try:
            out = change(conn)
        except commands.CommandError as e:
            return _error(_STATUS.get(e.code, 422), e.code, e.message, e.hint)
        conn.commit()
    publish(request.app.state.bus, pid, "commands", name=name)
    if name == "seat_owner":  # runs may have waited for it
        request.app.state.flow.dispatch_resumed()
    return out


@router.post("/adopt", response_model=None)
def adopt(pid: str, body: Adopt, request: Request, background: BackgroundTasks) -> dict | JSONResponse:
    """Accept the waiting proposal. `line` is what the person typed in place of the architect's command. The yes for
    a setup or test command of an attached project is followed by the test run on its main (flow/first_tests.py)."""
    flow = request.app.state.flow

    def change(conn: sqlite3.Connection) -> dict:
        by = request.app.state.actor
        sha256 = body.sha256
        if body.name in testline.NAMES and sha256 is not None and testline.named(conn, pid, body.name, sha256) is not None:  # on main first
            sha256 = testline.commit_it(conn, flow.project(conn, pid), body.name, sha256, body.line, by)
        elif body.name == "test" and body.line and body.line.strip():
            # a typed line replaces what moshpit found, or nothing; _typed_test decides under the write lock what it
            # cannot replace: an offer that arrived meanwhile, or a command accepted already
            sha256 = _typed_test(conn, pid, body.sha256, body.line, by)  # the store only: no file, no commit
        elif sha256 is None:
            raise commands.CommandError("VALIDATION_ERROR", "body.sha256: Field required")
        value = commands.adopt(conn, pid, body.name, sha256, by=by, unasked=body.unasked)
        return {"name": body.name, "value" if body.name in commands.SETTINGS else "argv": value}

    out = _change(pid, body.name, request, change)
    if not isinstance(out, JSONResponse):
        if body.name in ("test", "setup"):  # a retry that setup held back is as much waiting for this yes
            flow.test_command_accepted(pid)
            app = request.app.state  # after the answer, in a thread: the run takes as long as the commands do
            background.add_task(first_tests.run, app.db_path, app.bus, app.runs.data_dir, pid)
        if body.name in ("acceptance", "test"):
            flow.release_command_waiting(pid)
    return out


@router.post("/unasked", response_model=None)
def unasked(pid: str, body: Unasked, request: Request) -> dict | JSONResponse:
    """Let builders run the accepted test command without asking."""
    def change(conn: sqlite3.Connection) -> dict:
        commands.allow_unasked(conn, pid, body.line, by=request.app.state.actor)
        return {"name": "test"}
    return _change(pid, "test", request, change)


@router.post("/asking", response_model=None)
def asking(pid: str, body: Unasked, request: Request) -> dict | JSONResponse:
    """Go on asking before a builder runs the accepted test command: it is not offered again."""
    def change(conn: sqlite3.Connection) -> dict:
        commands.keep_asking(conn, pid, body.line, by=request.app.state.actor)
        return {"name": "test"}
    return _change(pid, "test", request, change)


@router.post("/ask-each-time", response_model=None)
def ask_each_time(pid: str, request: Request) -> dict | JSONResponse:
    """Take back that builders run the accepted test command without asking. It stays accepted."""
    def change(conn: sqlite3.Connection) -> dict:
        commands.ask_each_time(conn, pid, by=request.app.state.actor)
        return {"name": "test"}
    return _change(pid, "test", request, change)


@router.post("/remove", response_model=None)
def remove(pid: str, body: Remove, request: Request) -> dict | JSONResponse:
    """Take an accepted command back. One that the repository still has waits for the operator again."""
    def change(conn: sqlite3.Connection) -> dict:
        commands.remove(conn, pid, body.name, by=request.app.state.actor)
        return {"name": body.name}
    return _change(pid, body.name, request, change)
