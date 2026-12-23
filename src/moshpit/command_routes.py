"""The operator's routes to review and adopt command proposals. No agent tool or MCP tool offers them."""

import contextlib
import sqlite3

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from moshpit import commands, db
from moshpit.fs_routes import refuse_unless_operator_ui, sandbox_off_message

router = APIRouter(prefix="/v1/projects/{pid}/commands")

# status of a refused adoption; any other code is a bad request body
_STATUS = {"NO_PROPOSAL": 404, "PROPOSAL_CHANGED": 409, "PROPOSAL_ADOPTED": 409}


class Adopt(BaseModel):
    name: str
    sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$")  # of the proposal text the operator was shown


def _error(status: int, code: str, message: str, hint: str = "") -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message, "details": [hint] if hint else []}},
                        status_code=status)


def _missing(conn: sqlite3.Connection, pid: str) -> JSONResponse | None:
    if conn.execute("SELECT 1 FROM project WHERE id = ?", (pid,)).fetchone():
        return None
    return _error(404, "PROJECT_NOT_FOUND", f"project '{pid}' not found")


@router.get("", response_model=None)
def list_commands(pid: str, request: Request) -> dict | JSONResponse:
    """`proposals` wait for the operator; `skipped` are old values that cannot be a command; `blocked` says why
    nothing can be adopted now, or is null."""
    refused = refuse_unless_operator_ui(request, writes_commands=False)
    if refused:
        return refused
    with contextlib.closing(db.connect(request.app.state.db_path)) as conn:
        return _missing(conn, pid) or {"proposals": commands.pending(conn, pid),
                                       "skipped": db.skipped_commands(conn, pid), "blocked": sandbox_off_message()}


@router.post("/adopt", response_model=None)
def adopt(pid: str, body: Adopt, request: Request) -> dict | JSONResponse:
    refused = refuse_unless_operator_ui(request, writes_commands=True)
    if refused:
        return refused
    with contextlib.closing(db.connect(request.app.state.db_path)) as conn:
        missing = _missing(conn, pid)
        if missing:
            return missing
        try:
            argv = commands.adopt(conn, pid, body.name, body.sha256, by=request.app.state.actor)
        except commands.CommandError as e:
            return _error(_STATUS.get(e.code, 422), e.code, e.message, e.hint)
        conn.commit()
    return {"name": body.name, "argv": argv}
