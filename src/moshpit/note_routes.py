"""The notes: list, write, delete and put back. Taking them into a plan is part of /planning/start."""

import sqlite3
from collections.abc import Iterator

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from moshpit import db, notes
from moshpit.fs_routes import refuse_unless_moshpit_page
from moshpit.gates.errors import GateError

router = APIRouter(prefix="/v1")


class NewNote(BaseModel):
    text: str = Field(max_length=notes.MAX_TEXT)
    page: str = Field(max_length=200, pattern=r"^/[A-Za-z0-9._~/-]*$")  # a UI path, without a query

    @field_validator("text")
    @classmethod
    def not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("write something")
        return v.strip()


def _conn(request: Request) -> Iterator[sqlite3.Connection]:
    c = db.connect(request.app.state.db_path)
    try:
        yield c
    finally:
        c.close()


Conn = Depends(_conn)


@router.get("/notes")
def list_notes(c: sqlite3.Connection = Conn) -> dict:
    return {"items": notes.listed(c)}


@router.post("/projects/{pid}/notes", status_code=201, response_model=None)
def write_note(pid: str, body: NewNote, request: Request, c: sqlite3.Connection = Conn) -> dict | JSONResponse:
    """The server names the author. Errors: FOREIGN_ORIGIN (not from moshpit's page), NOT_FOUND (no such project)."""
    if refused := refuse_unless_moshpit_page(request):
        return refused
    if not c.execute("SELECT 1 FROM project WHERE id = ?", (pid,)).fetchone():
        raise GateError(404, "NOT_FOUND", f"project {pid} not found")
    note = notes.add(c, pid, body.text, body.page, request.app.state.actor)
    c.commit()
    return note


@router.delete("/notes/{nid}", response_model=None)
def delete_note(nid: str, request: Request, c: sqlite3.Connection = Conn) -> dict | JSONResponse:
    """Errors: FOREIGN_ORIGIN, NOTE_CHANGED (gone, or taken into a plan)."""
    if refused := refuse_unless_moshpit_page(request):
        return refused
    notes.delete(c, nid, request.app.state.actor)
    c.commit()
    return {"id": nid}


@router.post("/notes/{nid}/put-back", response_model=None)
def put_note_back(nid: str, request: Request, c: sqlite3.Connection = Conn) -> dict | JSONResponse:
    """Errors: FOREIGN_ORIGIN, NOTE_CHANGED (gone, or not taken)."""
    if refused := refuse_unless_moshpit_page(request):
        return refused
    notes.put_back(c, nid, request.app.state.actor)
    c.commit()
    return {"id": nid}
