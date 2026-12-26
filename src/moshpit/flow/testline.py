"""The test command of a project that has none: the architect names it in Discovery, and it is in force once a person
accepted the exact text. Accepting writes that one line into project.yaml on main and commits it first; a commit that
fails accepts nothing. See commands.py for the store."""

import json
import re
import sqlite3
from pathlib import Path

from moshpit import commands, db
from moshpit.flow import merge
from moshpit.flow.gitio import REPO_LOCK, clean_error, commit_paths, head, restoring
from moshpit.gates.errors import GateError
from moshpit.loader import LoadError, project_from_text
from moshpit.safe_read import ReadError, read_text_safe, write_bytes_under
from moshpit.sync import PROJECT_FILE

_LINE = re.compile(r"^test_command:.*$", re.MULTILINE)


def _one_line(text: str) -> str:
    """The card shows one line and one line is committed: a second one would be a script."""
    text = text.strip()
    if len(text.splitlines()) > 1:
        raise commands.CommandError("COMMAND_INVALID", "the test command must be one line")
    return text


def name_it(conn: sqlite3.Connection, pid: str, agent_id: str, text: str) -> str:
    """Offer the architect's command to the person. A later one replaces the offer. Once a command is accepted the
    person's own text wins and nothing is offered. Returns the words for the architect."""
    if commands.get(conn, pid, "test") is not None:
        return "The project has an accepted test command already, so yours was not offered."
    if conn.execute("SELECT 1 FROM repo_command WHERE project_id = ? AND name = 'test'", (pid,)).fetchone():
        return ("project.yaml has a test_command line already, so yours was not offered. A change goes into that"
                " line.")
    commands.propose(conn, pid, "test", _one_line(text), None, None, commands.ARCHITECT, actor_type="agent",
                     actor_id=agent_id)
    conn.commit()
    return "The test command waits for the person to accept it."


def named(conn: sqlite3.Connection, pid: str, sha256: str) -> str | None:
    """The text of the architect's waiting offer with this sha256, else None."""
    return next((p["text"] for p in commands.pending(conn, pid)
                 if p["name"] == "test" and p["sha256"] == sha256 and p["reason"] == commands.ARCHITECT), None)


def commit_it(conn: sqlite3.Connection, project: dict, sha256: str, line: str | None, by: str) -> str:
    """A person accepts the architect's offer `sha256`, or `line` in its place when they typed another: put that line on
    main. Returns the sha256 of the proposal the caller then adopts, in the same transaction."""
    db.begin_write(conn)
    pid, repo = project["id"], Path(project["repo_path"])
    offered = named(conn, pid, sha256)
    if offered is None:
        raise commands.CommandError("PROPOSAL_CHANGED", "the proposal changed since it was shown",
                                    "reload the project commands and review the new text")
    text = _one_line(line or "") or offered
    if text != offered:  # the store first: what it refuses is refused before the file changes
        own = commands.propose(conn, pid, "test", text, PROJECT_FILE, None, commands.ARCHITECT, actor_type="human",
                               actor_id=by)
        if own is None:
            raise commands.CommandError("PROPOSAL_ADOPTED", "this command is accepted already",
                                        "reload the project commands")
        sha256 = own["sha256"]
    with REPO_LOCK:
        merge.require_checkout(str(repo), project["main_branch"])
        try:
            _commit_line(repo, text)
        except (GateError, ReadError, OSError) as e:
            raise commands.CommandError("COMMIT_FAILED", f"the line was not committed and nothing was accepted:"
                                        f" {clean_error(e, repo)}") from None
        commit = head(repo)
    conn.execute("DELETE FROM repo_command WHERE project_id = ? AND name = 'test'", (pid,))
    commands.note_repo(conn, pid, "test", text, PROJECT_FILE, commit)
    return sha256


def _commit_line(repo: Path, text: str) -> None:
    """Set the test_command line of project.yaml and commit that file. On a failure the file is as it was."""
    try:
        old = read_text_safe(repo / PROJECT_FILE)
    except ReadError:
        raise commands.CommandError("PROJECT_FILE_UNREADABLE", "project.yaml cannot be read") from None
    try:
        present = project_from_text(old).test_command
    except LoadError:
        raise commands.CommandError("PROJECT_FILE_UNREADABLE", "project.yaml cannot be read") from None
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
    data = new.encode()
    with restoring(repo, [PROJECT_FILE]) as wrote:
        folder, name = PROJECT_FILE.split("/")
        write_bytes_under(repo, (folder,), name, data)
        wrote[PROJECT_FILE] = data
        commit_paths(repo, [PROJECT_FILE], "Set the test command")
