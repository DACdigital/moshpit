"""An agent proposes a new role, or a new definition of one. The `role` gate decides.

`proposal` checks the definition and writes nothing. `apply` writes the file and commits it, in the transaction of the
decision, the way `prompt_edit` saves a text. A role with more tools or budget than the proposing agent's own role
needs a person, whatever the gate rules and the autonomy mode say."""

import hashlib
import json
import os
import sqlite3
from importlib import resources
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from moshpit import audit, db, prompt_edit
from moshpit.flow.gitio import (REPO_LOCK, GitReadError, branch_sha, clean_error, commit_paths, git, head_blob,
                                 restore_file)
from moshpit.gates.errors import GateError
from moshpit.loader import RoleDef
from moshpit.safe_read import ReadError, read_bytes_under, write_bytes_under
from moshpit.sync import add_role_row

FOLDER = (".moshpit", "roles")
KEPT = ("eval_command", "gates")  # a command to run and gate rules: a person writes those in the file


def _rel(oid: str) -> str:
    return f".moshpit/roles/{oid}.md"


def _bad(message: str) -> GateError:
    return GateError(422, "BAD_ROLE", message)


def _strings(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in (*_strings(k), *_strings(v))]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return [value] if isinstance(value, str) else []


def _render(role: RoleDef) -> str:
    meta = role.model_dump(exclude={"prompt"}, exclude_none=True)
    return f"---\n{yaml.safe_dump(meta, sort_keys=False, allow_unicode=True)}---\n{role.prompt}\n"


def _parse(text: str) -> RoleDef:
    """The role in this file text, read the way the loader reads it."""
    parts = text.split("---", 2)
    meta = yaml.safe_load(parts[1])
    return RoleDef(**meta, prompt=parts[2].strip())


def _committed(repo: Path, oid: str) -> str | None:
    """The text of the role file, or None when there is none. The file must be what HEAD holds: agents can write here."""
    try:
        committed = head_blob(repo, _rel(oid))
        try:
            raw = read_bytes_under(repo, FOLDER, f"{oid}.md")
        except ReadError:
            if os.path.lexists(repo / _rel(oid)) or committed is not None:
                raise
            return None
        if raw != committed:
            raise GateError(409, "ROLE_UNCOMMITTED", f"{_rel(oid)} has changes that are not committed. "
                                                     "Commit or drop them in the project repo first.")
        return raw.decode("utf-8")
    except (ReadError, GitReadError, UnicodeDecodeError):
        raise GateError(409, "ROLE_UNREADABLE", f"{_rel(oid)} is missing, damaged or a link. "
                                                "Repair it in the project repo.") from None


def _rule_sets_exist(conn: sqlite3.Connection, pid: str, role: RoleDef) -> None:
    known = {r[0] for r in conn.execute("SELECT id FROM rule_set WHERE project_id = ?", (pid,))}
    if missing := [r for r in role.rule_sets if r not in known]:
        raise _bad(f"unknown rule set: {', '.join(missing)}")  # the whole project would fail to load


def needs_person(conn: sqlite3.Connection, pid: str, agent_id: str, role: RoleDef) -> list[str]:
    """Why only a person may approve this role for this proposing agent; empty when the gate rules decide."""
    own = conn.execute("SELECT r.* FROM agent a JOIN role r ON r.project_id = a.project_id AND r.id = a.role_id"
                       " WHERE a.project_id = ? AND a.id = ?", (pid, agent_id)).fetchone()
    if not own:
        return ["the proposing agent has no role to compare with"]
    tools, budget = json.loads(own["tools"]), json.loads(own["budget"])
    why = []
    if more := sorted(set(role.tools.allow) - set(tools.get("allow", []))):
        why.append(f"allows tools the proposer does not have: {', '.join(more)}")
    if dropped := sorted(set(tools.get("deny", [])) - set(role.tools.deny)):
        why.append(f"drops deny rules of the proposer: {', '.join(dropped)}")
    if more := sorted(set(role.mcp_servers) - set(json.loads(own["mcp_servers"]))):
        why.append(f"adds MCP servers: {', '.join(more)}")
    if role.mode == "build" and own["mode"] != "build":
        why.append("builds, the proposer only plans")
    mine = {**budget, "max_sessions_per_task": json.loads(own["context"]).get("max_sessions_per_task", 3)}
    theirs = {**role.budget.model_dump(), "max_sessions_per_task": role.context.max_sessions_per_task}
    for key, value in theirs.items():  # no limit is the most there is
        if mine.get(key) is not None and (value is None or value > mine[key]):
            why.append(f"raises {key} from {mine[key]} to {'no limit' if value is None else value}")
    lead = conn.execute("SELECT lead_role FROM project WHERE id = ?", (pid,)).fetchone()[0]
    shipped = {f.name.removesuffix(".md") for f in resources.files("moshpit").joinpath("template", "default", "roles").iterdir()}
    if role.id == lead or role.id in shipped:
        why.append(f"moshpit gives the role id {role.id} rights of its own")
    return why


def proposal(conn: sqlite3.Connection, pid: str, agent_id: str, fields: dict[str, Any]) -> dict[str, Any]:
    """A checked role for the payload of a `role` gate. Writes nothing. For a role that exists, the given fields
    replace its fields. `base` is the hash of the file the proposal was made for."""
    project = prompt_edit._project(conn, pid)
    own = conn.execute("SELECT r.tools, r.budget FROM agent a JOIN role r ON r.project_id = a.project_id AND"
                       " r.id = a.role_id WHERE a.project_id = ? AND a.id = ?", (pid, agent_id)).fetchone()
    if not own:
        raise GateError(404, "AGENT_NOT_FOUND", f"agent '{agent_id}' not found")
    try:  # the id names a file: check it before anything is read
        oid = RoleDef.model_validate({"id": fields.get("id"), "name": "x", "label": "x", "model": "x", "purpose": "x",
                                      "avatar_family": {"base": "x", "color": "x", "glyph": "x"}}).id
    except ValidationError:
        raise _bad("id: give a short name of small letters, digits and dashes") from None
    with REPO_LOCK:
        prompt_edit._on_main(project)
        old = _committed(Path(project["repo_path"]), oid)
    if old is None:
        now: dict[str, Any] = {
            "name": oid, "label": oid.upper(), "model": "sonnet", "budget": json.loads(own["budget"]),
            "avatar_family": {"base": "shield", "color": "cyan", "glyph": "server"},
            "tools": {"allow": [], "deny": json.loads(own["tools"]).get("deny", [])},
            "created_by": f"agent:{agent_id}"}
        before: dict[str, Any] = {}
    else:
        now = before = _parse(old).model_dump(exclude_none=True)
    for key in KEPT:
        if key in fields and fields[key] != before.get(key, {} if key == "gates" else None):
            raise _bad(f"{key}: an agent cannot set it; a person writes it in {_rel(oid)}")
    try:
        role = RoleDef.model_validate({**now, **fields, "status": "active",
                                       "created_by": now.get("created_by", "moshpit")})
    except ValidationError as e:
        raise _bad("; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())[:500]) from None
    _rule_sets_exist(conn, pid, role)
    role = role.model_copy(update={"prompt": prompt_edit._lines(role.prompt)})
    text = _render(role)
    if not role.prompt:
        raise _bad("prompt: the text of a role must not be empty")
    for value in _strings(role.model_dump()):  # not the file text: YAML writes some characters as escapes
        if not prompt_edit._plain(value):
            raise _bad("the role has a control character")
        if where := prompt_edit._hidden(value):  # the one who decides must see all of it
            raise _bad(f"the role has a character nobody can see: {where}")
    if why := prompt_edit._unshowable(text):
        raise _bad(why)
    if _parse(text) != role:  # for example `---` inside a value: the loader would read another role
        raise _bad("the file would not read back as proposed; take `---` out of the settings")
    shown = "" if old is None else _render(_parse(old))  # so the difference holds real changes only
    if text == shown:
        raise GateError(409, "ROLE_SAME", "The role is already like this.")
    return {"id": oid, "text": text, "base": None if old is None else hashlib.sha256(old.encode()).hexdigest(),
            "diff": prompt_edit.difference(shown, text), "why_person": needs_person(conn, pid, agent_id, role)}


def apply(conn: sqlite3.Connection, a: dict[str, Any], *, actor_type: str, actor_id: str) -> None:
    """Write, commit and load the role of an approved proposal, in the transaction of the decision."""
    p, pid = a["payload"]["new_role"], a["project_id"]
    oid, rel = p["id"], _rel(p["id"])
    project = prompt_edit._project(conn, pid)
    repo, role = Path(project["repo_path"]), _parse(p["text"])
    if actor_type != "human" and (why := needs_person(conn, pid, a["agent_id"], role)):  # checked again: rights move
        raise GateError(403, "HUMAN_ONLY", f"only a person can approve this role: {'; '.join(why)}")
    _rule_sets_exist(conn, pid, role)
    with REPO_LOCK:
        prompt_edit._on_main(project)
        old = _committed(repo, oid)
        if old != p["text"]:  # equal: an earlier save reached git and not the database
            if (None if old is None else hashlib.sha256(old.encode()).hexdigest()) != p["base"]:
                raise GateError(409, "ROLE_CHANGED", "The role file changed since the proposal, so it was not saved. "
                                                     "Reject it: the agent can propose again.")
            try:
                write_bytes_under(repo, FOLDER, f"{oid}.md", p["text"].encode())
                if commit_paths(repo, [rel], f"Save role {oid}") is None:
                    raise GateError(409, "NOTHING_COMMITTED", "git saw no change")
            except Exception as e:
                restore_file(repo, rel, None if old is None else old.encode())  # never raises
                raise GateError(409, "ROLE_NOT_SAVED", f"Saving failed: {clean_error(e, repo)}") from None
        commit = branch_sha(repo, project["main_branch"])
        synced = project["synced_commit"]
        if synced:  # move it only when this file is all that changed in the definition
            r = git(repo, "diff", "--name-only", "--no-renames", synced, commit, "--", ".moshpit", check=False)
            if r.returncode == 0 and set(r.stdout.splitlines()) <= {rel}:
                conn.execute("UPDATE project SET synced_commit = ? WHERE id = ?", (commit, pid))
        conn.execute("DELETE FROM role WHERE project_id = ? AND id = ?", (pid, oid))
        add_role_row(conn, pid, role, db.now())
    audit.record(conn, pid, "saved role", "role", oid,
                 {"file": rel, "commit": commit, "approval": a["id"], "proposed_by": a["agent_id"]},
                 actor_type=actor_type, actor_id=actor_id)
