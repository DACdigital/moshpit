"""The one rule of a project that nobody signed yet, and what it refuses.

A first reading makes the project's rows before the person's yes (flow/reading_page.py). Until the signature or "Skip
reading" the folder must stay as it is, so such a project starts no lead, run or task and takes no write. What still
works: the reading and its readers, notes, a stop, the signature and "Skip reading".

Who asks: every write route of a project (`guard_write`), the run manager, the MCP tools, the command line, and the
steps that moshpit takes by itself without a task."""

import re
import sqlite3

from fastapi import Request

from moshpit import db
from moshpit.gates.errors import GateError

CODE = "PROJECT_NOT_SIGNED"
MESSAGE = "this project is not signed yet: sign What's built or skip the reading first"
# An attached folder whose rows a reading made. 'looking' has none: a project on that folder is then the person's own.
_WAITING = "('reading', 'to_sign')"
# The writes of a project that still go through, as paths under it: a note, and the end of a run.
_OPEN = re.compile(r"/notes|/runs/[^/]+/(stop|interrupt)")


def folder_waits(conn: sqlite3.Connection, repo_path: str) -> bool:
    return conn.execute(f"SELECT 1 FROM attach WHERE repo_path = ? AND state IN {_WAITING}",
                        (repo_path,)).fetchone() is not None


def waits(conn: sqlite3.Connection, project_id: str) -> bool:
    """True when the project is one that nobody signed yet."""
    row = conn.execute("SELECT repo_path FROM project WHERE id = ?", (project_id,)).fetchone()
    return row is not None and folder_waits(conn, row[0])


def refuse(conn: sqlite3.Connection, project_id: str) -> None:
    if waits(conn, project_id):
        raise GateError(409, CODE, MESSAGE)


def guard_write(request: Request) -> None:
    """A dependency of every route of the app, so a route added later is covered too. Reads pass."""
    pid = request.path_params.get("pid")
    if pid is None or request.method in ("GET", "HEAD", "OPTIONS"):
        return
    # what comes after the project's id; a path of another shape matches nothing open, so it is refused
    if _OPEN.fullmatch(request.url.path.partition(f"/projects/{pid}")[2]):
        return
    conn = db.connect(request.app.state.db_path)
    try:
        refuse(conn, pid)
    finally:
        conn.close()
