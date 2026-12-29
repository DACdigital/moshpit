"""Attaching an existing project: look at its folder before anything of moshpit is written there.

An attached folder is only a row of `attach`, not a project: no agent, run, start step or other write route knows it, so
nothing can change the folder before the person says yes. The one write is the fetch's, to the remote-tracking refs."""

import json
import sqlite3
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, field_validator

from moshpit import db
from moshpit.db import now
from moshpit.flow.attach import read_state, top
from moshpit.flow.attach_fetch import fetched_state
from moshpit.gates.errors import GateError
from moshpit.pathguard import FsError, check_dir
from moshpit.project_types import as_list
from moshpit.template import TemplateError, check_not_removed, register_branch, slugify

router = APIRouter(prefix="/v1")


class NewAttach(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    repo_path: str = Field(min_length=1)
    project_type: str | list[str] | None = None
    max_parallel_agents: int | None = Field(default=None, ge=1, le=200, strict=True)
    share: float | None = Field(default=None, gt=0, le=100)

    @field_validator("name")
    @classmethod
    def not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("write a name")
        return v.strip()

    @field_validator("project_type")
    @classmethod
    def known(cls, v: str | list[str] | None) -> list[str] | None:
        return None if v is None else as_list(v)


def _conn(request: Request) -> Iterator[sqlite3.Connection]:
    c = db.connect(request.app.state.db_path)
    try:
        yield c
    finally:
        c.close()


Conn = Depends(_conn)


def _folder(request: Request, typed: str) -> Path:
    """The real path of a folder a person may work in: the top of a clone with its own `.git` and a commit."""
    try:
        typed = str(Path(typed).expanduser())
    except RuntimeError:  # ~user that does not exist
        pass
    try:
        repo = check_dir(typed, request.app.state.runs.data_dir, db_path=request.app.state.db_path)
    except FsError as e:
        raise GateError(e.status, e.code, e.message) from None
    return top(repo)[0]


def _row(conn: sqlite3.Connection, aid: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM attach WHERE id = ?", (aid,)).fetchone()
    if not row:
        raise GateError(404, "ATTACH_NOT_FOUND", f"no attached project '{aid}'")
    return row


def _view(row: sqlite3.Row, checkout: dict) -> dict:
    """`folder` is the folder as it is now; `first_look` what the look that made the record found about the remote."""
    # our fetch writes no FETCH_HEAD: the last fetch is the newer of ours and of one the person made
    times = [t for t in (row["fetched_at"], checkout["last_fetch"]) if t]
    folder = {k: v for k, v in checkout.items() if k != "fetch_problem"}
    folder["last_fetch"] = max(times, key=datetime.fromisoformat, default=None)
    return {**{k: row[k] for k in ("id", "name", "repo_path", "state", "branch")}, "commit": row["commit_sha"],
            "folder": folder, "first_look": {"at": row["created_at"], "fetch_problem": row["fetch_problem"]}}


def _refuse_taken(conn: sqlite3.Connection, aid: str, repo: Path) -> None:
    if conn.execute("SELECT 1 FROM project WHERE id = ? OR repo_path = ? UNION ALL "
                    "SELECT 1 FROM attach WHERE id = ? OR repo_path = ?", (aid, str(repo)) * 2).fetchone():
        raise GateError(409, "PROJECT_EXISTS", "a project with this name or folder is already there")


@router.post("/attach", status_code=201)
def create(body: NewAttach, request: Request, conn: sqlite3.Connection = Conn) -> dict:
    repo = _folder(request, body.repo_path)
    moshpit = repo / ".moshpit"
    if moshpit.exists() or moshpit.is_symlink():
        raise GateError(409, "ALREADY_HAS_MOSHPIT", "this folder already has .moshpit/: add it as a project instead")
    try:
        branch = register_branch(repo)  # what a yes will commit on; refused now, not after the reading
        check_not_removed(repo)
        aid = slugify(body.name)
    except TemplateError as e:
        raise GateError(409, "ATTACH_REFUSED", str(e)) from None
    types = None if body.project_type is None else json.dumps(body.project_type)
    _refuse_taken(conn, aid, repo)  # a refused folder is not fetched
    # the look comes before the row: a look that fails leaves none, and no lock is held while git or the remote answers
    checkout = fetched_state(repo)
    try:
        switched = register_branch(repo) != branch
    except TemplateError:
        switched = True
    if switched:
        raise GateError(409, "ATTACH_REFUSED", "the branch was switched while the folder was looked at; try again")
    db.begin_write(conn)
    _refuse_taken(conn, aid, repo)  # again: another request may have come meanwhile
    conn.execute("INSERT INTO attach (id, name, repo_path, state, branch, commit_sha, project_type, max_agents, share,"
                 " fetched_at, fetch_problem, created_at) VALUES (?,?,?,'looking',?,?,?,?,?,?,?,?)",
                 (aid, body.name, str(repo), branch, checkout["commit"], types, body.max_parallel_agents, body.share,
                  None if checkout["fetch_problem"] else checkout["last_fetch"], checkout["fetch_problem"], now()))
    conn.commit()
    return _view(_row(conn, aid), checkout)


@router.get("/attach/{aid}")
def get(aid: str, request: Request, conn: sqlite3.Connection = Conn) -> dict:
    """The state of the folder as it is now. Nothing is fetched and nothing is written."""
    row = _row(conn, aid)
    return _view(row, read_state(_folder(request, row["repo_path"])))
