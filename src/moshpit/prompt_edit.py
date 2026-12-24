"""A person edits the text of a role, or the extra instructions of one agent.

`save_prompt` is the one way to write either: a commit of one file to the project repo. Only the text below the front
matter changes, so an edit cannot touch tools, limits, permissions or gates. Agents can write in the checkout, so the
file must be exactly what HEAD on main holds; and only the prompt column is refreshed, never the whole definition
(`sync_project`), or an edit would activate whatever else lies uncommitted in the checkout.

The next run reads the new text from the database. A run that is already live keeps the old one."""

import contextlib
import difflib
import hashlib
import json
import sqlite3
import unicodedata
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any, Literal, cast

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from moshpit import audit, db
from moshpit.flow.gitio import (REPO_LOCK, GitReadError, branch_sha, clean_error, commit_paths, git, head_blob,
                                 restore_file)
from moshpit.fs_routes import refuse_unless_operator_ui
from moshpit.gates.errors import GateError
from moshpit.privacy import TEXT_CAP, safe_text, secret_line
from moshpit.safe_read import ReadError, read_bytes_under, read_text_safe, write_bytes_under

Kind = Literal["role", "agent"]
FOLDER = {"role": "roles", "agent": "agents"}
COLUMN = {"role": "prompt", "agent": "prompt_additions"}
ACTION = "edited prompt"
HOMES = "a home folder (/home/..., /Users/...)"  # any such path: a route like /home/settings looks the same
LOADED = "loaded prompt"  # the committed text went to the database, no new commit
REASON_MAX = 200
HISTORY_MAX = 20  # commits of the file that are looked at

router = APIRouter(prefix="/v1/projects/{pid}/prompts/{kind}/{oid}")


@dataclass(frozen=True)
class _File:
    raw: bytes
    front: str  # the front matter with both of its --- marks, exactly as in the file
    body: str

    @property
    def base(self) -> str:
        return hashlib.sha256(self.raw).hexdigest()


def _rel(kind: Kind, oid: str) -> str:
    return f".moshpit/{FOLDER[kind]}/{oid}.md"


def _lines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def _split(text: str) -> tuple[str, str] | None:
    """(front matter, text below it), cut where the loader cuts. None when there is no closed front matter."""
    parts = text.split("---", 2)
    if parts[0] or len(parts) < 3:
        return None
    return f"---{parts[1]}---", _lines(parts[2])


def _unshowable(text: str) -> str | None:
    """Why this text cannot be shown and edited, or None. Any other text is shown as it is, never with a part hidden:
    an edit would write the hidden form over the real one."""
    if len(text) > TEXT_CAP:
        return f"The text is too long to edit here (more than {TEXT_CAP} characters)."
    if line := secret_line(text):
        return f"Line {line} holds a key, a login in an address or a path in {HOMES}."
    return None


def _plain(text: str) -> bool:
    """No control character and no lone surrogate: text that git, the database and a screen all take as it is."""
    return all(c in "\n\t" or unicodedata.category(c) not in ("Cc", "Cs") for c in text)


# drawn as nothing, though their category is a letter or a mark; U+FE0F (a coloured emoji) is harmless and stays
_BLANK = frozenset(map(chr, (0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, *range(0x180B, 0x1810), 0x3164, 0xFFA0,
                             *range(0xFE00, 0xFE0F), *range(0xE0100, 0xE01F0))))


def _hidden(text: str) -> str:
    """Where the first character is that a person cannot see, or that changes the order of the others. "" for none."""
    for n, line in enumerate(text.split("\n"), 1):
        for c in line:
            if c in _BLANK or (c != "\t" and unicodedata.category(c) in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp")):
                return f"line {n} has U+{ord(c):04X}"
    return ""


def _row(conn: sqlite3.Connection, pid: str, kind: Kind, oid: str) -> sqlite3.Row:
    row = conn.execute(f"SELECT * FROM {kind} WHERE project_id = ? AND id = ?", (pid, oid)).fetchone()
    if not row:
        raise GateError(404, "PROMPT_NOT_FOUND", f"{kind} '{oid}' not found")
    return row


def _read(project: sqlite3.Row, kind: Kind, oid: str) -> _File:
    """The file, when it can be edited. Any reason why not is a 409 with a message for the person. Hold REPO_LOCK, so no
    commit is half done. `oid` is the id of a row, never free text."""
    repo, rel = Path(project["repo_path"]), _rel(kind, oid)
    main = f"refs/heads/{project['main_branch']}"
    if git(repo, "symbolic-ref", "-q", "HEAD", check=False).stdout.strip() != main:
        raise GateError(409, "NOT_ON_MAIN", f"The project folder is not on its main branch ({project['main_branch']}), "
                                            "so an edit would land on another branch. Switch it back first.")
    try:
        raw = read_bytes_under(repo, (".moshpit", FOLDER[kind]), f"{oid}.md")
        parts = _split(raw.decode("utf-8"))
        committed = head_blob(repo, rel)
    except (ReadError, UnicodeDecodeError, GitReadError):
        parts = None
    if parts is None:
        raise GateError(409, "PROMPT_UNREADABLE", f"{rel} is missing, damaged or a link. Repair it in the project repo.")
    if raw != committed:  # the commit would take the other change along, under this person's name
        raise GateError(409, "PROMPT_UNCOMMITTED", f"{rel} has changes that are not committed. "
                                                   "Commit or drop them in the project repo first.")
    if why := _unshowable(parts[1]):
        code = "PROMPT_TOO_LONG" if len(parts[1]) > TEXT_CAP else "PROMPT_HAS_SECRET"
        raise GateError(409, code, f"{why} Edit {rel} in the project repo.")
    return _File(raw, *parts)


def _checked(kind: Kind, text: str) -> str:
    """The new text as it will be stored."""
    text = _lines(text)
    if len(text) > TEXT_CAP or not _plain(text) or (kind == "role" and not text):
        raise GateError(422, "BAD_PROMPT_TEXT", f"The text must be plain text of at most {TEXT_CAP} characters, "
                                                "and the text of a role must not be empty.")
    if why := _unshowable(text):
        raise GateError(422, "PROMPT_HAS_SECRET", f"{why} Take it out: the text is committed to the project repo.")
    return text


def _checked_reason(reason: str) -> str:
    reason = " ".join(reason.split())
    if not reason or len(reason) > REASON_MAX or not _plain(reason) or _unshowable(reason):
        raise GateError(422, "BAD_REASON", f"Say why in 1 to {REASON_MAX} plain characters, with no key, login or path in {HOMES}.")
    return reason


def _commit(repo: Path, kind: Kind, oid: str, now: _File, text: str) -> str:
    """Write the file with the new text and commit it. On any failure the file is put back."""
    rel, new = _rel(kind, oid), f"{now.front}\n{text}\n" if text else f"{now.front}\n"
    try:
        write_bytes_under(repo, (".moshpit", FOLDER[kind]), f"{oid}.md", new.encode())
        commit = commit_paths(repo, [rel], f"Edit the prompt of {kind} {oid}")
        if commit is None:
            raise GateError(409, "NOTHING_COMMITTED", "git saw no change")
    except Exception as e:
        restore_file(repo, rel, now.raw)  # never raises
        raise GateError(409, "PROMPT_NOT_SAVED", f"Saving failed: {clean_error(e, repo)}") from None
    return commit


def _at(repo: Path | str, commit: str, rel: str) -> tuple[str, str] | None:
    """(front matter, text) of the file in that commit, or None when there is no such text."""
    try:
        return _split(git(repo, "show", f"{commit}:{rel}", check=False).stdout)
    except UnicodeDecodeError:
        return None


def _only_text_changed(repo: Path, old: str, new: str, rel: str, front: str) -> bool:
    """True when the definition differs between the two commits in the text of this one file and nothing else. Only then
    may `synced_commit` move: a run records it as the definition it used."""
    r = git(repo, "diff", "--name-only", "--no-renames", old, new, "--", ".moshpit", check=False)
    before = _at(repo, old, rel)
    return r.returncode == 0 and set(r.stdout.splitlines()) <= {rel} and before is not None and before[0] == front


def save_prompt(conn: sqlite3.Connection, project: sqlite3.Row, kind: Kind, oid: str, text: str, base: str,
                reason: str, *, actor_id: str, actor_type: str = "human", proposal: dict[str, Any] | None = None) -> str:
    """Write, commit and audit the new text; returns the commit id. `base` is the hash of the file the editor saw: when
    the file is another one now, nothing is written (409 PROMPT_CHANGED). When the file already holds the text and the
    database does not, the database takes it: no new commit, and the audit row says "loaded prompt".

    The caller decides who may do this. Takes the database write lock, then REPO_LOCK (the lock order), and commits.
    A caller with an open write transaction keeps it: it commits, or rolls back when this raises.
    `proposal` (approval id, proposing agent) goes to the audit row.
    When the database fails after the git commit, the file is right: a sync, or a save of the same text, loads it."""
    text, reason = _checked(kind, text), _checked_reason(reason)
    pid, repo, rel = project["id"], Path(project["repo_path"]), _rel(kind, oid)
    own = not conn.in_transaction
    if own:
        db.begin_write(conn)
    try:
        used = _row(conn, pid, kind, oid)[COLUMN[kind]]
        with REPO_LOCK:  # check, write, commit and refresh the row as one step: a view never sees half of it
            now = _read(project, kind, oid)
            if now.base != base:
                raise GateError(409, "PROMPT_CHANGED", "The text changed since you opened it. Look at the new text first.")
            if now.body == text == used:
                raise GateError(409, "PROMPT_SAME", "The new text is the same as the current one.")
            action = LOADED if now.body == text else ACTION
            commit = branch_sha(repo, project["main_branch"]) if action == LOADED \
                else _commit(repo, kind, oid, now, text)
            synced = conn.execute("SELECT synced_commit FROM project WHERE id = ?", (pid,)).fetchone()[0]
            if synced and _only_text_changed(repo, synced, commit, rel, now.front):
                synced = commit
            conn.execute(f"UPDATE {kind} SET {COLUMN[kind]} = ? WHERE project_id = ? AND id = ?", (text, pid, oid))
            conn.execute("UPDATE project SET synced_commit = ? WHERE id = ?", (synced, pid))
            audit.record(conn, pid, action, kind, oid, {"file": rel, "commit": commit, "reason": reason, **(proposal or {})},
                         actor_type=actor_type, actor_id=actor_id)
            if own:
                conn.commit()
    except BaseException:
        if own:
            conn.rollback()
        raise
    return commit


def proposal(conn: sqlite3.Connection, pid: str, asked_kind: str, oid: str, text: str, reason: str) -> dict[str, Any]:
    """A checked prompt change for the payload of a `role` gate. Writes nothing. `base` is the file it was made for."""
    if asked_kind not in FOLDER:
        raise GateError(422, "BAD_PROMPT_KIND", "kind is role (the text of a role) or agent (the extra instructions of one agent)")
    kind, project = cast(Kind, asked_kind), _project(conn, pid)
    _row(conn, pid, kind, oid)
    text = _checked(kind, text)
    if where := _hidden(text):  # an agent wrote it, and the one who decides must see all of it
        raise GateError(422, "BAD_PROMPT_TEXT", f"The text has a character nobody can see: {where}. Take it out.")
    if where := _hidden(_lines(reason)):
        raise GateError(422, "BAD_REASON", f"The reason has a character nobody can see: {where}. Take it out.")
    reason = _checked_reason(reason)
    with REPO_LOCK:
        now = _read(project, kind, oid)
    if now.body == text:
        raise GateError(409, "PROMPT_SAME", "The new text is the same as the current one.")
    return {"kind": kind, "id": oid, "text": text, "reason": reason, "base": now.base, "before": now.body,
            "diff": difference(now.body, text)}


def apply_proposal(conn: sqlite3.Connection, a: dict[str, Any], *, actor_type: str, actor_id: str) -> None:
    """Save the text of an approved proposal, in the transaction of the decision."""
    p = a["payload"]["prompt"]
    try:
        save_prompt(conn, _project(conn, a["project_id"]), p["kind"], p["id"], p["text"], p["base"], p["reason"],
                    actor_id=actor_id, actor_type=actor_type, proposal={"approval": a["id"], "proposed_by": a["agent_id"]})
    except GateError as e:
        if e.code != "PROMPT_CHANGED":
            raise
        raise GateError(409, e.code, "The text changed since the proposal, so it was not applied. Reject it: the agent "
                                     "can propose again.") from None


def undo_proposal(conn: sqlite3.Connection, a: dict[str, Any], *, actor_id: str) -> None:
    """A human reverses an applied proposal: the text before it comes back, unless somebody changed the text again."""
    p, project = a["payload"]["prompt"], _project(conn, a["project_id"])
    with REPO_LOCK:
        now = _read(project, p["kind"], p["id"])
    if now.body != p["text"]:
        raise GateError(409, "PROMPT_CHANGED", "The text changed after this approval. Go back to an older version in Crew.")
    save_prompt(conn, project, p["kind"], p["id"], p["before"], now.base, f"Undo of {a['id']}", actor_id=actor_id)


def _template(kind: Kind, oid: str) -> str | None:
    """The text moshpit ships now: of the role with this id (None for a role it does not have), or none for an agent."""
    if kind == "agent":
        return ""
    f = resources.files("moshpit").joinpath("template", "default", "roles", f"{oid}.md")
    if not f.is_file():
        return None
    parts = _split(read_text_safe(f, follow_symlinks=True))  # a package file, may be linked
    return parts[1] if parts else None


def _history(conn: sqlite3.Connection, project: sqlite3.Row, kind: Kind, oid: str) -> list[dict[str, Any]]:
    """The versions of the text, newest first, from git; who and why from the audit log. `who` is None for a commit made
    outside this editor. A commit that left the text alone (only settings changed) is no version."""
    repo, rel = project["repo_path"], _rel(kind, oid)
    edits = {json.loads(r["detail"])["commit"]: r for r in conn.execute(
        "SELECT * FROM audit_event WHERE project_id = ? AND action = ? AND object_type = ? AND object_id = ?",
        (project["id"], ACTION, kind, oid))}
    found: list[dict[str, Any]] = []
    for line in git(repo, "log", f"-{HISTORY_MAX}", "--format=%H %cI", "--", rel, check=False).stdout.splitlines():
        commit, _, at = line.partition(" ")
        parts = _at(repo, commit, rel)
        text = parts[1] if parts else None
        if found and found[-1]["text"] == text:
            found.pop()
        r = edits.get(commit)
        detail = json.loads(r["detail"]) if r else {}
        found.append({"commit": commit, "at": r["ts"] if r else at, "who": r["actor_id"] if r else None,
                      "reason": detail.get("reason"), "proposed_by": detail.get("proposed_by"), "text": text})
    return [{**v, "text": None if v["text"] is None or _unshowable(v["text"]) else v["text"]} for v in found]


def view(conn: sqlite3.Connection, project: sqlite3.Row, kind: Kind, oid: str) -> dict[str, Any]:
    """The text to edit, who gets it, the template text and the versions. `text` and `base` are None when it cannot be
    edited here, and `problem` says why. A `problem` beside a text: the agents still run another one."""
    _row(conn, project["id"], kind, oid)  # before the file: the id must be a row
    key = "role_id" if kind == "role" else "id"
    agents = conn.execute(f"SELECT id, stage_name FROM agent WHERE project_id = ? AND {key} = ? ORDER BY id",
                          (project["id"], oid)).fetchall()
    with REPO_LOCK:
        try:
            now, problem = _read(project, kind, oid), None
        except GateError as e:
            now, problem = None, e.message
        history = _history(conn, project, kind, oid)
        row = _row(conn, project["id"], kind, oid)  # again: a save may have ended just before the lock
    if now and now.body != row[COLUMN[kind]]:
        problem = "The agents still run an older text than the one in the project repo. Save this text to load it."
    return {"kind": kind, "id": oid, "name": safe_text(row["name" if kind == "role" else "stage_name"], secrets=True),
            "text": now.body if now else None, "base": now.base if now else None, "problem": problem,
            "agents": [{"id": a["id"], "stage_name": safe_text(a["stage_name"], secrets=True)} for a in agents],
            "template": _template(kind, oid), "history": history}


def difference(old: str, new: str) -> str:
    """A unified diff, the format `git diff` gives, so one component shows both. Empty when the texts are the same."""
    return "\n".join(difflib.unified_diff(old.split("\n"), new.split("\n"), "now", "after", lineterm=""))


class Preview(BaseModel):
    text: str


class Save(BaseModel):
    text: str
    base: str = Field(pattern=r"^[0-9a-f]{64}$")  # `base` of the view
    reason: str


def _project(conn: sqlite3.Connection, pid: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM project WHERE id = ?", (pid,)).fetchone()
    if not row:
        raise GateError(404, "PROJECT_NOT_FOUND", f"project '{pid}' not found")
    return row


@router.get("", response_model=None)
def get_prompt(pid: str, kind: Kind, oid: str, request: Request) -> dict[str, Any] | JSONResponse:
    if refused := refuse_unless_operator_ui(request, writes_commands=False):
        return refused
    with contextlib.closing(db.connect(request.app.state.db_path)) as conn:
        return view(conn, _project(conn, pid), kind, oid)


@router.post("/preview", response_model=None)
def preview(pid: str, kind: Kind, oid: str, body: Preview, request: Request) -> dict[str, Any] | JSONResponse:
    """The difference a save of this text would make. Writes nothing."""
    if refused := refuse_unless_operator_ui(request, writes_commands=False):
        return refused
    with contextlib.closing(db.connect(request.app.state.db_path)) as conn:
        project = _project(conn, pid)
        _row(conn, pid, kind, oid)
        text = _checked(kind, body.text)
        with REPO_LOCK:
            now = _read(project, kind, oid)
        return {"diff": difference(now.body, text)}


@router.put("", response_model=None)
def put_prompt(pid: str, kind: Kind, oid: str, body: Save, request: Request) -> dict[str, Any] | JSONResponse:
    """Save the text. Answers with the new view."""
    if refused := refuse_unless_operator_ui(request, writes_commands=False):
        return refused
    with contextlib.closing(db.connect(request.app.state.db_path)) as conn:
        project = _project(conn, pid)
        save_prompt(conn, project, kind, oid, body.text, body.base, body.reason, actor_id=request.app.state.actor)
        return view(conn, project, kind, oid)
