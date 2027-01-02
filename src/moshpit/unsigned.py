"""The one rule of a project that nobody signed yet, and what it refuses.

A first reading makes the project's rows before the person's yes (flow/reading_page.py). Until the signature or "Skip
reading" the folder must stay as it is, so such a project starts no lead, run or task and takes no write. What still
works: the reading and its readers, notes, a stop, the signature and "Skip reading".

Who asks: every write route of a project (`guard_write`), the run manager, the MCP tools, the command line, and the
steps that moshpit takes by itself without a task."""

import re
import sqlite3
from pathlib import Path

from fastapi import WebSocketException
from starlette.requests import HTTPConnection

from moshpit import db
from moshpit.gates.errors import GateError
from moshpit.safe_read import read_text_safe

CODE = "PROJECT_NOT_SIGNED"
MESSAGE = "this project is not signed yet: sign What's built or skip the reading first"
# An attached folder whose rows a reading made. 'looking' has none: a project on that folder is then the person's own.
_WAITING = "('reading', 'to_sign')"
# The writes of a project that still go through, as paths under it: a note, and the end of a run.
_OPEN = re.compile(r"/notes|/runs/[^/]+/(stop|interrupt)")


def folder_waits(conn: sqlite3.Connection, path: str, own: str = "") -> str | None:
    """What to refuse with when `path`, resolved, is a folder that nobody signed for, lies inside one, or belongs to
    the same git repository: a write there would be a write into that folder or its repository. The text names that
    folder; None when there is none. `own`: the attach row that is being signed or skipped, which does not count."""
    waiting = [(r[0], Path(r[1])) for r in conn.execute(
        f"SELECT name, repo_path FROM attach WHERE state IN {_WAITING} AND id != ?", (own,))]
    folder = Path(path)
    found = next((w for w in waiting if folder.is_relative_to(w[1])), None)
    shared = _git_dir(folder) if waiting and not found else None
    if shared is not None:
        found = next((w for w in waiting if _git_dir(w[1]) == shared), None)
    if found is None:
        return None
    return f"{found[0]} in {found[1]} is not signed yet: sign its What's built or skip its reading first"


def _git_dir(folder: Path) -> Path | None:
    """The git folder that all work trees of the repository around `folder` share, read from its files: no git runs.
    None outside a repository, or when its files cannot be read."""
    dot = next((p / ".git" for p in (folder, *folder.parents) if (p / ".git").exists()), None)
    if dot is None:
        return None
    try:
        if not dot.is_dir():  # a linked work tree: "gitdir: <folder>"
            named = read_text_safe(dot, follow_symlinks=True).strip().removeprefix("gitdir: ")
            dot = dot.parent / named
        if (dot / "commondir").is_file():
            dot = dot / read_text_safe(dot / "commondir", follow_symlinks=True).strip()
        return dot.resolve()
    except (OSError, ValueError):  # ValueError: a ReadError, or a NUL byte in a named path
        return None


def waiting_row(conn: sqlite3.Connection, project_id: str) -> str | None:
    """The attached folder's id when the project is one that nobody signed yet: a reading made its rows with the
    folder's own path. None for every other project."""
    row = conn.execute(f"SELECT a.id FROM project p JOIN attach a ON a.repo_path = p.repo_path WHERE p.id = ?"
                       f" AND a.state IN {_WAITING}", (project_id,)).fetchone()
    return row[0] if row else None


def waits(conn: sqlite3.Connection, project_id: str) -> bool:
    return waiting_row(conn, project_id) is not None


def refuse(conn: sqlite3.Connection, project_id: str) -> None:
    if waits(conn, project_id):
        raise GateError(409, CODE, MESSAGE)


def guard_write(link: HTTPConnection) -> None:
    """A dependency of the app's FastAPI routes, also of one added later; a plain Starlette route or a mount gets no
    dependency, so this does not see it. Reads pass. A FastAPI websocket of a project can carry a write at any time,
    so each one counts as a write and no path of it is open."""
    pid = link.path_params.get("pid")
    if pid is None:
        return
    websocket = link.scope["type"] == "websocket"
    if not websocket:
        if link.scope["method"] in ("GET", "HEAD", "OPTIONS"):
            return
        # what comes after the project's id; a path of another shape matches nothing open, so it is refused
        if _OPEN.fullmatch(link.url.path.partition(f"/projects/{pid}")[2]):
            return
    conn = db.connect(link.app.state.db_path)
    try:
        refuse(conn, pid)
    except GateError as e:
        if not websocket:
            raise
        raise WebSocketException(1008, e.message) from None  # before accept; an HTTP answer cannot be given
    finally:
        conn.close()
