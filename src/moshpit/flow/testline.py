"""The test command and the app's start command of a project that has none: the architect names them in Discovery, and
each is in force once a person accepted the exact text. Accepting writes the line, or the `mobile_check` block with
moshpit's own address, into project.yaml on main and commits it first; a commit that fails accepts nothing. See
commands.py for the store."""

import json
import re
import sqlite3
from pathlib import Path

from moshpit import commands, db
from moshpit.flow import merge
from moshpit.flow.gitio import REPO_LOCK, clean_error, commit_paths, head, restoring
from moshpit.gates.errors import GateError
from moshpit.loader import LoadError, ProjectDef, project_from_text
from moshpit.safe_read import ReadError, read_text_safe, write_bytes_under
from moshpit.sync import PROJECT_FILE

_LINE = re.compile(r"^test_command:.*$", re.MULTILINE)
NAMES = {"test": "test command", "mobile_start": "start command"}  # what the architect can name
ADDRESS = "http://127.0.0.1:{port}/"  # where the started app answers: moshpit's, never the architect's


def one_line(text: str, name: str) -> str:
    """The card shows one line and one line is committed: a second one would be a script."""
    text = text.strip()
    if len(text.splitlines()) > 1:
        raise commands.CommandError("COMMAND_INVALID", f"the {NAMES[name]} must be one line")
    if name == "mobile_start" and not any("{port}" in word.replace("${port}", "") for word in commands.offer(text)[1]):
        raise commands.CommandError("COMMAND_INVALID", "the start command must hold {port}, where the app listens")
    return text


def name_it(conn: sqlite3.Connection, pid: str, agent_id: str, text: str) -> str:
    """Offer the architect's command to the person. A later one replaces the offer. Once a command is accepted the
    person's own text wins and nothing is offered. Returns the words for the architect."""
    if commands.get(conn, pid, "test") is not None:
        return "The project has an accepted test command already, so yours was not offered."
    # only the project file's own row counts: a command moshpit found in the test files is noted under the file's
    # name, and that is no test_command line of project.yaml
    if conn.execute("SELECT 1 FROM repo_command WHERE project_id = ? AND name = 'test' AND source_file = ?",
                    (pid, PROJECT_FILE)).fetchone():
        return ("project.yaml has a test_command line already, so yours was not offered. A change goes into that"
                " line.")
    return _offer(conn, pid, "test", agent_id, text)


def name_start(conn: sqlite3.Connection, pid: str, agent_id: str, text: str) -> str:
    """As name_it, for the command that starts the app. A project with a mobile_check of its own gets no offer."""
    if commands.get(conn, pid, "mobile_start") is not None:
        return "The project has an accepted start command already, so yours was not offered."
    repo = conn.execute("SELECT repo_path FROM project WHERE id = ?", (pid,)).fetchone()["repo_path"]
    if _has_check(_read(Path(repo))):
        return "project.yaml has a mobile_check already, so yours was not offered. A change goes into that block."
    return _offer(conn, pid, "mobile_start", agent_id, text)


def _offer(conn: sqlite3.Connection, pid: str, name: str, agent_id: str, text: str) -> str:
    commands.propose(conn, pid, name, one_line(text, name), None, None, commands.ARCHITECT, actor_type="agent",
                     actor_id=agent_id)
    conn.commit()
    return f"The {NAMES[name]} waits for the person to accept it."


def named(conn: sqlite3.Connection, pid: str, name: str, sha256: str) -> str | None:
    """The text of the architect's waiting offer with this sha256, else None."""
    return next((p["text"] for p in commands.pending(conn, pid)
                 if p["name"] == name and p["sha256"] == sha256 and p["reason"] == commands.ARCHITECT), None)


def commit_it(conn: sqlite3.Connection, project: dict, name: str, sha256: str, line: str | None, by: str) -> str:
    """A person accepts the architect's offer `sha256` of `name`, or `line` in its place when they typed another: put it
    on main. Returns the sha256 of the proposal the caller then adopts, in the same transaction."""
    db.begin_write(conn)
    pid, repo = project["id"], Path(project["repo_path"])
    offered = named(conn, pid, name, sha256)
    if offered is None:
        raise commands.CommandError("PROPOSAL_CHANGED", "the proposal changed since it was shown",
                                    "reload the project commands and review the new text")
    text = one_line(line, name) if line and line.strip() else offered
    if text != offered:  # the store first: what it refuses is refused before the file changes
        own = commands.propose(conn, pid, name, text, PROJECT_FILE, None, commands.ARCHITECT, actor_type="human",
                               actor_id=by)
        if own is None:
            raise commands.CommandError("PROPOSAL_ADOPTED", "this command is accepted already",
                                        "reload the project commands")
        sha256 = own["sha256"]
    with REPO_LOCK:
        merge.require_checkout(str(repo), project["main_branch"])
        try:
            (_commit_line if name == "test" else _commit_block)(repo, text)
        except (GateError, ReadError, OSError) as e:
            raise commands.CommandError("COMMIT_FAILED", f"the line was not committed and nothing was accepted:"
                                        f" {clean_error(e, repo)}") from None
        commit = head(repo)
    conn.execute("DELETE FROM repo_command WHERE project_id = ? AND name = ?", (pid, name))
    commands.note_repo(conn, pid, name, text, PROJECT_FILE, commit)
    return sha256


def _read(repo: Path) -> str:
    try:
        return read_text_safe(repo / PROJECT_FILE)
    except ReadError:
        raise commands.CommandError("PROJECT_FILE_UNREADABLE", "project.yaml cannot be read") from None


def _parsed(text: str) -> ProjectDef:
    try:
        return project_from_text(text)
    except LoadError:
        raise commands.CommandError("PROJECT_FILE_UNREADABLE", "project.yaml cannot be read") from None


def _has_check(text: str) -> bool:
    """Does the file set mobile_check, also to nothing: asked of what is read from it, as a key has many spellings."""
    return "mobile_check" in _parsed(text).model_fields_set


def _commit_line(repo: Path, text: str) -> None:
    """Set the test_command line of project.yaml and commit that file. On a failure the file is as it was."""
    old = _read(repo)
    present = _parsed(old).test_command
    if present and present != text:  # a line a person or a merge put there is never written over
        raise commands.CommandError("PROJECT_HAS_COMMAND", "project.yaml has a test_command line already",
                                    "sync the project and accept that one")
    if present == text:
        return
    line = f"test_command: {json.dumps(text)}"  # a JSON string is a YAML string
    new = _LINE.sub(lambda _: line, old) if _LINE.search(old) else old.rstrip("\n") + f"\n{line}\n"
    try:
        written = project_from_text(new).test_command
    except LoadError:
        written = None
    if written != text:
        raise commands.CommandError("PROJECT_FILE_UNREADABLE", "the line cannot be added to project.yaml",
                                    "set test_command there yourself, commit it, and sync the project")
    _write(repo, new, "Set the test command")


def _commit_block(repo: Path, text: str) -> None:
    """As _commit_line, for the mobile_check block: the start command and moshpit's address."""
    old = _read(repo)
    check = _parsed(old).mobile_check
    if check and check.start_command == text and check.url == ADDRESS:
        return
    if _has_check(old):  # a person's or a merge's block is never written into
        raise commands.CommandError("PROJECT_HAS_COMMAND", "project.yaml has a mobile_check already",
                                    "set start_command there yourself, commit it, and sync the project")
    new = (old.rstrip("\n") + f"\nmobile_check:\n  start_command: {json.dumps(text)}\n  url: {json.dumps(ADDRESS)}\n")
    try:
        written = project_from_text(new).mobile_check
    except LoadError:
        written = None
    if not written or written.start_command != text:
        raise commands.CommandError("PROJECT_FILE_UNREADABLE", "the lines cannot be added to project.yaml",
                                    "set mobile_check there yourself, commit it, and sync the project")
    _write(repo, new, "Set the start command")


def _write(repo: Path, new: str, message: str) -> None:
    data = new.encode()
    with restoring(repo, [PROJECT_FILE]) as wrote:
        folder, name = PROJECT_FILE.split("/")
        write_bytes_under(repo, (folder,), name, data)
        wrote[PROJECT_FILE] = data
        commit_paths(repo, [PROJECT_FILE], message)
