"""The person's routes to the shared findings of a project: the list, and dropping one. Agents curate with the
lead's tools."""

import contextlib
import sqlite3
from typing import Annotated

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from moshpit import db
from moshpit.flow import team_findings
from moshpit.fs_routes import refuse_unless_operator_ui

router = APIRouter(prefix="/v1/projects/{pid}/findings")


class Drop(BaseModel):
    reason: str


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message, "details": []}}, status_code=status)


def _project(conn: sqlite3.Connection, pid: str) -> sqlite3.Row | None:
    return conn.execute("SELECT repo_path, main_branch FROM project WHERE id = ?", (pid,)).fetchone()


@router.get("", response_model=None)
def list_findings(pid: str, request: Request, ids: Annotated[list[str] | None, Query(alias="id")] = None) -> dict | JSONResponse:
    """`on`: builders of this project get and leave findings. `total` also counts the older ones not listed.
    With `id`, only those findings, however old."""
    with contextlib.closing(db.connect(request.app.state.db_path)) as conn:
        project = _project(conn, pid)
        if not project:
            return _error(404, "PROJECT_NOT_FOUND", f"project '{pid}' not found")
        findings, total = team_findings.rows(conn, project["repo_path"], project["main_branch"], pid, ids=ids)
    return {"on": team_findings.switched_on(request.app.state.runs.data_dir, pid), "findings": findings,
            "total": total}


@router.post("/{finding_id}/drop", response_model=None)
def drop_finding(pid: str, finding_id: str, body: Drop, request: Request) -> dict | JSONResponse:
    refused = refuse_unless_operator_ui(request)
    if refused:
        return refused
    with contextlib.closing(db.connect(request.app.state.db_path)) as conn:
        try:
            team_findings.drop(conn, pid, finding_id, body.reason, request.app.state.actor, actor_type="human")
        except team_findings.NotActive:
            return _error(409, "NOT_ACTIVE", "this finding is not in use")
        except ValueError:
            return _error(422, "BAD_REASON", f"reason must be 1 to {team_findings.MAX_TEXT['checked']} characters")
    return {"id": finding_id}
