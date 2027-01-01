"""The first reading of an attached folder on its page: its state, a person's start and a person's stop.

Switched off (`app.state.reading_on`), nothing starts: see flow/reading_page.py for what has to come first."""

import asyncio
import json
import sqlite3

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from moshpit import stops
from moshpit.attach_routes import Conn, _folder, _refuse_moshpit, _row
from moshpit.flow import reading, reading_page
from moshpit.flow.readers import LIMIT_USD
from moshpit.gates.errors import GateError

router = APIRouter(prefix="/v1")


class Start(BaseModel):
    areas: list[str] | None = None  # the ticked ones; None for all, and for "Read the rest"
    quick: bool = False  # one reader for the whole project
    limit_usd: float = Field(default=LIMIT_USD, gt=0, le=1000)  # what this start may spend


@router.get("/attach/{aid}/reading")
def get(aid: str, request: Request, conn: sqlite3.Connection = Conn) -> dict:
    row = _row(conn, aid)
    if not request.app.state.reading_on:
        return {"on": False}
    started = conn.execute("SELECT 1 FROM reading WHERE project_id = ?", (aid,)).fetchone()
    areas = [] if started else reading_page.area_names(_folder(request, row["repo_path"]), row["commit_sha"])
    return reading_page.view(conn, aid, areas)


@router.post("/attach/{aid}/reading", status_code=201)
async def start(aid: str, body: Start, request: Request, conn: sqlite3.Connection = Conn) -> dict:
    row = _row(conn, aid)
    if not request.app.state.reading_on:
        raise GateError(409, "READING_OFF", "reading a project is not switched on")
    repo = _folder(request, row["repo_path"])
    names = None if body.quick else body.areas
    if names is not None:
        if not names:
            raise GateError(422, "NO_AREA", "tick at least one area")
        known = {name for name, _ in await asyncio.to_thread(reading_page.area_names, repo, row["commit_sha"])}
        if not set(names) <= known:
            raise GateError(422, "UNKNOWN_AREA", "an area you named is not one of this project's")

    # no await from here to the project's rows: two starts cannot both make them
    row = _row(conn, aid)
    if row["state"] not in ("looking", "reading"):
        raise GateError(409, "ATTACH_STATE", f"this folder is '{row['state']}'; it is not read from here")
    _refuse_moshpit(repo)
    project = conn.execute("SELECT repo_path FROM project WHERE id = ?", (aid,)).fetchone()
    if project is None:
        if conn.execute("SELECT 1 FROM project WHERE repo_path = ?", (str(repo),)).fetchone():
            raise GateError(409, "PROJECT_EXISTS", "a project with this folder is already there")
        types = None if row["project_type"] is None else json.loads(row["project_type"])
        reading_page.make_project(conn, row, repo, types, request.app.state.actor)
    elif row["state"] != "reading" or project["repo_path"] != str(repo):
        raise GateError(409, "PROJECT_EXISTS", "a project with this name is already there")

    with stops.by_person():
        # the limit counts the whole reading, so what was spent before is on top of what this start may spend
        await request.app.state.readers.start(
            aid, row["commit_sha"], names, reading.spent_usd(conn, aid) + body.limit_usd, request.app.state.actor,
            whole=reading_page.WHOLE if body.quick else None)
    return {"id": aid}


@router.post("/attach/{aid}/reading/stop")
async def stop(aid: str, request: Request, conn: sqlite3.Connection = Conn) -> dict:
    """"Stop and use what is read". Also with the reading switched off: a stop is always taken."""
    _row(conn, aid)
    if not conn.execute("SELECT 1 FROM reading WHERE project_id = ? AND state = 'running'", (aid,)).fetchone():
        raise GateError(409, "READING_NOT_RUNNING", "this project is not being read")
    await request.app.state.readers.stop(aid, request.app.state.actor)
    return {"id": aid}
