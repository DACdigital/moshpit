"""A person's yes to the red tests a project already had (flow/known_red.py). Both routes take moshpit's own page or
a signed-in phone, and no agent tool or MCP tool offers them."""

import contextlib

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from moshpit import db
from moshpit.flow import known_red
from moshpit.fs_routes import refuse_unless_operator_ui

router = APIRouter(prefix="/v1/projects/{pid}/known-red")


class Accept(BaseModel):
    names: list[str] = Field(min_length=1, max_length=5000)


@router.get("", response_model=None)
def read(pid: str, request: Request) -> dict | JSONResponse:
    if refused := refuse_unless_operator_ui(request):
        return refused
    with contextlib.closing(db.connect(request.app.state.db_path)) as conn:
        return known_red.view(conn, pid)


@router.post("", response_model=None)
def accept(pid: str, body: Accept, request: Request) -> dict | JSONResponse:
    """`names` are the ones the page showed: a list that changed meanwhile is refused."""
    if refused := refuse_unless_operator_ui(request):
        return refused
    with contextlib.closing(db.connect(request.app.state.db_path)) as conn:
        known_red.accept(conn, pid, body.names, request.app.state.actor)
        return known_red.view(conn, pid)
