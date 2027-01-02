"""Attaching an existing project: look at its folder before anything of moshpit is written there.

An attached folder is only a row of `attach`, not a project: no agent, run, start step or other write route knows it, so
nothing can change the folder before the person says yes. The one write before that is the fetch's, to the
remote-tracking refs. "Skip reading" is a yes: it writes `.moshpit/`, commits it and makes the project."""

import json
import sqlite3
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, field_validator

from moshpit import audit, built_store, db, notes, unsigned
from moshpit.db import now
from moshpit.flow import discovery, first_tests
from moshpit.flow.attach import commit_files, read_state, top
from moshpit.flow.areas import cut
from moshpit.flow.attach_fetch import fetched_state
from moshpit.flow.codemap import shown
from moshpit.gates.errors import GateError
from moshpit.loader import LoadError
from moshpit.pathguard import FsError, check_dir
from moshpit.project_types import as_list
from moshpit.sync import sync_project
from moshpit.template import (CommitFailed, TemplateError, check_not_removed, give_identity, register_branch, slugify,
                              write_template)
from moshpit.worktree import DEFAULT_WORKTREE_DIR, check_worktree_dir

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


def _refuse_moshpit(repo: Path, advice: str = "add it as a project instead") -> None:
    moshpit = repo / ".moshpit"
    if moshpit.exists() or moshpit.is_symlink():
        raise GateError(409, "ALREADY_HAS_MOSHPIT", f"this folder already has .moshpit/: {advice}")


def _view(conn: sqlite3.Connection, row: sqlite3.Row, checkout: dict) -> dict:
    """`folder` is the folder as it is now; `first_look` what the look that made the record found about the remote;
    `first_tests` the stored test run on main (flow/first_tests.py), or None when none ran."""
    # our fetch writes no FETCH_HEAD: the last fetch is the newer of ours and of one the person made
    times = [t for t in (row["fetched_at"], checkout["last_fetch"]) if t]
    folder = {k: v for k, v in checkout.items() if k != "fetch_problem"}
    folder["last_fetch"] = max(times, key=datetime.fromisoformat, default=None)
    return {**{k: row[k] for k in ("id", "name", "repo_path", "state", "branch")}, "commit": row["commit_sha"],
            "folder": folder, "first_look": {"at": row["created_at"], "fetch_problem": row["fetch_problem"]},
            "first_tests": first_tests.view(conn, row["id"])}


def _refuse_taken(conn: sqlite3.Connection, aid: str, repo: Path) -> None:
    if conn.execute("SELECT 1 FROM project WHERE id = ? OR repo_path = ? UNION ALL "
                    "SELECT 1 FROM attach WHERE id = ? OR repo_path = ?", (aid, str(repo)) * 2).fetchone():
        raise GateError(409, "PROJECT_EXISTS", "a project with this name or folder is already there")


@router.get("/check-folder")
def check_folder(path: str, request: Request, conn: sqlite3.Connection = Conn) -> dict:
    """Read-only: does the typed folder already hold code? The wizard's Next asks before it advances. A folder whose
    attach row still waits answers that row's id, so the wizard can open the page of the row instead of trying to make
    a second one. A missing folder, a folder outside the roots and a denied path answer as every route answers them;
    no file content is ever read."""
    try:
        repo = _folder(request, path)
    except GateError as e:
        if e.code != "NOT_READABLE_REPO":
            raise
        return {"holds_code": False}  # not the top of a git repository with a commit: no code there yet
    try:
        _refuse_moshpit(repo)
    except GateError:
        return {"holds_code": False}  # it already is a moshpit project
    waiting = conn.execute("SELECT id FROM attach WHERE repo_path = ? AND state IN ('looking', 'reading')",
                           (str(repo),)).fetchone()
    if waiting:
        return {"holds_code": True, "attach_id": waiting["id"]}  # a row waits for this folder: open its page
    return {"holds_code": True}


@router.post("/attach", status_code=201)
def create(body: NewAttach, request: Request, conn: sqlite3.Connection = Conn) -> dict:
    repo = _folder(request, body.repo_path)
    # a folder inside a waiting one, or of its repository: an attach and a skip would write there
    if unsigned.folder_waits(conn, str(repo)):
        raise GateError(409, unsigned.CODE, unsigned.MESSAGE)
    _refuse_moshpit(repo)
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
    return _view(conn, _row(conn, aid), checkout)


MAX_LISTED = 200  # paths the page sends for one area or for left out; the counts stay true


@router.get("/attach/{aid}")
def get(aid: str, request: Request, conn: sqlite3.Connection = Conn) -> dict:
    """The state of the folder as it is now, with the areas its files cut into. Nothing is fetched, nothing written."""
    row = _row(conn, aid)
    repo = _folder(request, row["repo_path"])
    cut_areas = cut(commit_files(repo, row["commit_sha"]))
    areas = [{**a, "name": shown(a["name"]), "files": [shown(p) for p in a["files"][:MAX_LISTED]]}
             for a in cut_areas["areas"]]
    left_out = [(shown(p), reason) for p, reason in cut_areas["left_out"][:MAX_LISTED]]
    return {**_view(conn, row, read_state(repo)), "note": row["note"], "areas": areas, "left_out": left_out,
            "left_out_total": len(cut_areas["left_out"])}


@router.get("/projects/{pid}/first-tests")
def project_first_tests(pid: str, conn: sqlite3.Connection = Conn) -> dict:
    """The stored test run on main for the project's page; None when none ran. Reads only the store."""
    if not conn.execute("SELECT 1 FROM project WHERE id = ?", (pid,)).fetchone():
        raise GateError(404, "PROJECT_NOT_FOUND", f"project '{pid}' not found")
    return {"first_tests": first_tests.view(conn, pid)}


def close(conn: sqlite3.Connection, pid: str, aid: str, actor: str, state: str = "skipped",
          action: str = "skipped reading") -> None:
    """The yes, in the transaction that makes or saves project `pid`: it starts in Build, with no Discovery. A project
    that a reading made has its rows already, so its phase is moved here too."""
    note = conn.execute("SELECT note FROM attach WHERE id = ?", (aid,)).fetchone()["note"]
    if note:
        notes.add(conn, pid, note, "/attach", actor)
    conn.execute("UPDATE phase SET status = 'done' WHERE project_id = ? AND id IN ('discovery', 'design')", (pid,))
    conn.execute("UPDATE phase SET status = 'active', started_at = COALESCE(started_at, ?)"
                 " WHERE project_id = ? AND id = 'build'", (now(), pid))
    conn.execute("UPDATE project SET current_phase = 'build' WHERE id = ?", (pid,))
    conn.execute("UPDATE attach SET state = ? WHERE id = ?", (state, aid))
    audit.record(conn, pid, action, "project", pid, {}, actor_id=actor)


def ready_to_write(conn: sqlite3.Connection, request: Request, row: sqlite3.Row,
                   advice: str = "add it as a project instead") -> Path:
    """The folder of an attach row, when moshpit's own files may be committed there now.
    `advice`: what to say to do when the folder has `.moshpit/` already."""
    repo = _folder(request, row["repo_path"])
    if unsigned.folder_waits(conn, str(repo), own=row["id"]):  # asked at the attach too; a reading may start since
        raise GateError(409, unsigned.CODE, unsigned.MESSAGE)
    _refuse_moshpit(repo, advice)
    try:
        switched = register_branch(repo) != row["branch"]
        check_not_removed(repo)
    except TemplateError as e:
        raise GateError(409, "ATTACH_REFUSED", str(e)) from None
    if switched:
        raise GateError(409, "ATTACH_REFUSED", f"check out {row['branch']}, the branch that was looked at, and try again")
    if why := check_worktree_dir(repo, DEFAULT_WORKTREE_DIR):  # the load would refuse it, after the commit
        raise GateError(409, "ATTACH_REFUSED", why)
    return repo


def write_files(request: Request, row: sqlite3.Row, repo: Path, built: str | None = None,
                retry: str = "remove .moshpit/ and skip again, or commit it yourself and add the folder as a project"
                ) -> None:
    """moshpit's own files, committed on the recorded branch, for a project that starts in Build with no brief.
    `built` is the copy of "What's built"; `retry` says what to do after a failed commit."""
    app = request.app.state
    owner = discovery.decision_owner(app.runs.data_dir, row["id"], app.actor)
    types = None if row["project_type"] is None else json.loads(row["project_type"])
    try:
        give_identity(repo, row["id"])
        write_template(repo, row["name"], row["id"], project_type=types, share=row["share"], phase="build",
                       max_agents=row["max_agents"], main_branch=row["branch"], brief=discovery.brief_with_owner(owner),
                       built=built)
    except CommitFailed as e:
        what = ".moshpit/ and .gitignore were" if e.gitignore else ".moshpit/ was"
        raise GateError(409, "COMMIT_FAILED", f"{what} written but git did not commit. Fix what stops the commit, then "
                        + retry) from None
    except OSError:
        raise GateError(409, "WRITE_FAILED", "the project files could not be written; check the folder, remove "
                        ".moshpit/ if it is there and try again") from None


@router.post("/attach/{aid}/skip", status_code=201)
async def skip(aid: str, request: Request, conn: sqlite3.Connection = Conn) -> dict:
    """The person's "Skip reading". `async` with no await: two requests cannot both write."""
    row = _row(conn, aid)
    # 'reading' that is over or never began, with no line stored: there is nothing to sign, so it may be skipped
    unread = (row["state"] == "reading" and not request.app.state.readers.busy(aid)
              and not conn.execute("SELECT 1 FROM reading WHERE project_id = ? AND state = 'running'", (aid,)).fetchone()
              and not built_store.lines(conn, aid))
    if row["state"] != "looking" and not unread:
        raise GateError(409, "ATTACH_STATE", f"this folder is '{row['state']}'; there is no reading to skip")
    repo = ready_to_write(conn, request, row)
    taken = [(p["id"], p["repo_path"]) for p in
             conn.execute("SELECT id, repo_path FROM project WHERE id = ? OR repo_path = ?", (aid, str(repo)))]
    if taken and not (unread and taken == [(aid, str(repo))]):  # the rows that the start of the reading made
        raise GateError(409, "PROJECT_EXISTS", "a project with this name or folder is already there")
    write_files(request, row, repo)
    actor = request.app.state.actor
    try:
        sync_project(conn, repo, actor_id=actor, then=lambda c, pid: close(c, pid, aid, actor))
    except LoadError as e:
        raise GateError(422, "INVALID_DEFINITION", "the files are committed but cannot be loaded; fix what is named, "
                        "then add the folder as a project", e.problems) from None
    discovery.note_decision_owner(conn, aid, repo)
    return {**_view(conn, _row(conn, aid), read_state(repo)), "project_id": aid}


MAX_NOTE = 2000
WAITING = ("looking", "reading")  # before the yes: the note is still kept on the attach row


class Note(BaseModel):
    note: str


@router.post("/attach/{aid}/note", status_code=200)
def save_note(aid: str, body: Note, conn: sqlite3.Connection = Conn) -> dict:
    """The note a person writes while waiting, kept on the attach row. A note over the limit is refused plainly."""
    row = _row(conn, aid)
    if row["state"] not in WAITING:
        raise GateError(409, "ATTACH_STATE", "this folder has already started; its note is in the project's notes")
    note = body.note.strip()
    if len(note) > MAX_NOTE:
        raise GateError(422, "NOTE_TOO_LONG", f"the note is over {MAX_NOTE} characters; write a shorter one")
    db.begin_write(conn)
    row = _row(conn, aid)  # read the row again: a start can land while this waited for the lock
    if row["state"] not in WAITING:
        raise GateError(409, "ATTACH_STATE", "this folder has already started; its note is in the project's notes")
    conn.execute("UPDATE attach SET note = ? WHERE id = ?", (note or None, aid))
    conn.commit()
    return {"id": aid, "note": note or None, "state": row["state"]}
