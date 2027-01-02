"""The page's side of the project's own rules. Only a person ticks them: moshpit's own page or a signed-in phone, and
no agent tool or MCP tool offers it."""

import sqlite3

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from moshpit.attach_routes import Conn
from moshpit.built_routes import Person
from moshpit.flow import project_rules
from moshpit.gates.errors import GateError

router = APIRouter(prefix="/v1/attach/{aid}/built/rules")


def _project(conn: sqlite3.Connection, aid: str) -> dict:
    row = conn.execute("SELECT p.* FROM project p JOIN attach a ON a.id = p.id AND a.repo_path = p.repo_path"
                       " WHERE p.id = ?", (aid,)).fetchone()
    if not row:
        raise GateError(409, "NOT_READ", "this folder has not been read")
    return dict(row)


@router.get("")
def rules(aid: str, conn: sqlite3.Connection = Conn) -> dict:
    return {"files": project_rules.view(conn, _project(conn, aid))}


class Pick(BaseModel):
    path: str
    sha: str


class Picks(BaseModel):
    files: list[Pick] = Field(max_length=project_rules.MAX_FILES)


@router.post("", dependencies=[Person])
def accept(aid: str, body: Picks, request: Request, conn: sqlite3.Connection = Conn) -> dict:
    """The whole ticked set, each file with the id of the content the person saw. `files` is null when the set is
    saved and the files cannot be read now."""
    project = _project(conn, aid)
    project_rules.accept(conn, project, {f.path: f.sha for f in body.files}, request.app.state.actor)
    conn.commit()
    try:
        return {"files": project_rules.view(conn, project)}
    except GateError:
        return {"files": None}
