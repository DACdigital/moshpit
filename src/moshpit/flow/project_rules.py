"""The project's own rules: instruction files of the repository that a person ticked.

The accepted text is kept in the database, where no agent tool writes, and is what the agents get: a file that is
changed or deleted afterwards changes nothing until a person accepts again. Files are read from the main branch,
never from a working copy."""

import re
import sqlite3

from moshpit import audit, built_store, db
from moshpit.flow import built_text
from moshpit.flow.gitio import branch_sha, git_bytes
from moshpit.gates.errors import GateError
from moshpit.marks import unmark
from moshpit.privacy import unseen

# What agent tools and contributors read as instructions. moshpit's own folder is never one.
_PATTERN = re.compile(r"(^|/)(CLAUDE|AGENTS|GEMINI|CONTRIBUTING)\.md$|(^|/)\.(claude|cursor)/.*\.(md|mdc)$"
                      r"|(^|/)\.cursorrules$|^\.github/copilot-instructions\.md$")
_PLAIN = ("100644", "100755")  # a link or a submodule is no file of rules
MAX_FILE = 12_000  # characters of one file
MAX_SET = 24_000  # of all ticked files: they are part of every system prompt
MAX_FILES = 200  # listed
# Roles that never get them: the ones that never get What's built, and the reader of the code.
NO_RULES = (*built_text.NO_TOOL, "reader")
HEAD = ("Rules of this project: instruction files of its repository that a person accepted. Follow them. Where they "
        "differ from moshpit's rules, your role or your task, those win.")
END = "(end of the rules of this project)"


def _shown(text: str) -> str:
    """The text with each character a person cannot see written out, so what they tick is all there is."""
    text = text.removeprefix("\ufeff").replace("\r\n", "\n")  # a byte order mark says how to read, no more
    return "".join(f"<U+{ord(c):04X}>" if c != "\n" and unseen(c) else c for c in text)


def _block(rules: list[tuple[str, str]]) -> str:
    """The rule set as the agents get it, from (path, accepted text)."""
    files = [f"### {unmark(path)}\n{body.strip()}" for path, body in rules]
    return "\n\n".join([HEAD, *files, END])


def candidates(repo: str, branch: str) -> dict[str, dict]:
    """path -> {sha, text, why}: the instruction files of the branch head. `why`: why it cannot be ticked."""
    r = git_bytes(repo, "ls-tree", "-r", "-z", "-l", branch_sha(repo, branch))
    if r.returncode:
        raise GateError(409, "GIT_FAILED", "the files of the main branch could not be listed")
    out: dict[str, dict] = {}
    for entry in filter(None, r.stdout.split(b"\0")):
        meta, _, raw = entry.partition(b"\t")
        mode, _, sha, size = meta.decode().split()
        path = raw.decode(errors="replace")
        if (mode not in _PLAIN or path.startswith(".moshpit/") or not _PATTERN.search(path)
                or not path.isprintable() or any(map(unseen, path)) or "\ufffd" in path or len(out) >= MAX_FILES):
            continue
        if not size.isdigit():  # git says BAD for a blob it does not have
            raise GateError(409, "GIT_FAILED", "a file of the main branch could not be read")
        text, why = None, None
        if int(size) > MAX_FILE * 4:
            why = "too long"
        else:
            blob = git_bytes(repo, "cat-file", "blob", sha)
            if blob.returncode:
                raise GateError(409, "GIT_FAILED", "a file of the main branch could not be read")
            try:
                text = blob.stdout.decode()
            except UnicodeDecodeError:
                why = "not text"
        if text is not None:
            if "\0" in text:
                text, why = None, "not text"
            elif len(text := _shown(text)) > MAX_FILE:
                text, why = None, "too long"
            else:
                text = unmark(built_store.clean(text))  # what the person sees is what the agents get
        out[path] = {"sha": sha, "text": text, "why": why}
    return out


def _accepted(conn: sqlite3.Connection, pid: str) -> dict[str, sqlite3.Row]:
    return {r["path"]: r for r in conn.execute("SELECT * FROM project_rule WHERE project_id = ? ORDER BY path", (pid,))}


def view(conn: sqlite3.Connection, project: dict) -> list[dict]:
    """The files for the page. `state`: new, accepted, changed (`accepted_text` is in force) or gone."""
    now, kept = candidates(project["repo_path"], project["main_branch"]), _accepted(conn, project["id"])
    out = []
    for path in sorted({*now, *kept}):
        file, old = now.get(path), kept.get(path)
        if file is None:  # then it is kept: the path came from one of the two
            entry = {"path": path, "state": "gone", "sha": kept[path]["sha"], "text": kept[path]["body"], "why": None}
        else:
            state = "new" if old is None else "accepted" if file["sha"] == old["sha"] else "changed"
            entry = {"path": path, "state": state, **file}
        if old is not None:
            entry |= {"accepted_sha": old["sha"], "accepted_text": old["body"]}
        out.append(entry)
    return out


def accept(conn: sqlite3.Connection, project: dict, picks: dict[str, str], actor: str) -> None:
    """A person's ticked set, path -> the id of the content they saw. It replaces the set as a whole. The id of the
    accepted content keeps that text, whatever the file is now. No commit."""
    pid = project["id"]
    before = _accepted(conn, pid)
    # Unticking needs no git: the files are read only when a pick is not the text that is kept already.
    unticks = all(path in before and before[path]["sha"] == sha for path, sha in picks.items())
    now = {} if unticks else candidates(project["repo_path"], project["main_branch"])
    db.begin_write(conn)
    kept = _accepted(conn, pid)
    rows = []
    for path, sha in sorted(picks.items()):
        old, file = kept.get(path), now.get(path)
        if old is not None and old["sha"] == sha:
            rows.append(tuple(old))
        elif file is None or file["sha"] != sha:
            raise GateError(409, "RULE_CHANGED", "a file changed since you loaded the page; read it again")
        elif file["text"] is None:
            raise GateError(409, "NOT_A_RULE", f"{path} cannot be accepted: {file['why']}")
        else:
            rows.append((pid, path, sha, file["text"], actor, db.now()))
    if len(_block([(r[1], r[3]) for r in rows])) > MAX_SET:
        raise GateError(409, "RULES_TOO_LONG", f"the ticked files are over {MAX_SET} characters together; tick fewer")
    conn.execute("DELETE FROM project_rule WHERE project_id = ?", (pid,))
    conn.executemany("INSERT INTO project_rule (project_id, path, sha, body, accepted_by, accepted_at)"
                     " VALUES (?, ?, ?, ?, ?, ?)", rows)
    audit.record(conn, pid, "accepted project rules", "project", pid, {"files": {r[1]: r[2] for r in rows}},
                 actor_id=actor)


def bodies(conn: sqlite3.Connection, pid: str, role_id: str) -> list[tuple[str, str]]:
    """The accepted rules as one more rule set of a run; empty for a role that never gets them."""
    kept = {} if role_id in NO_RULES else _accepted(conn, pid)
    if not kept:
        return []
    return [("project-rules", _block([(path, r["body"]) for path, r in kept.items()]))]
