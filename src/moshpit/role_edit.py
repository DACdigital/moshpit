"""An agent proposes a new role, or a new definition of one. The `role` gate decides.

`proposal` checks the definition and writes nothing. `apply` writes the file and commits it, in the transaction of the
decision, the way `prompt_edit` saves a text. A role with more than the proposing agent's own role, or than it has now,
needs a person, whatever the gate rules and the autonomy mode say."""

import hashlib
import json
import math
import os
import sqlite3
from importlib import resources
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from moshpit import audit, db, models, prompt_edit
from moshpit.flow.gitio import (REPO_LOCK, GitReadError, branch_sha, clean_error, commit_paths, git, head_blob,
                                 restore_file)
from moshpit.gates.errors import GateError
from moshpit.integrations.config import ConfigError
from moshpit.loader import RoleDef
from moshpit.safe_read import ReadError, read_bytes_under, write_bytes_under
from moshpit.sync import add_role_row

FOLDER = (".moshpit", "roles")
KEPT: dict[str, object] = dict(eval_command=None, gates={})  # a person writes these in the file: a command to run, gate rules (unset value)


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
    """The role in this file text, read the way the loader reads it. ValueError and others when it is damaged."""
    if not text.startswith("---"):
        raise ValueError("no front matter")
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


def _from_row(row: sqlite3.Row) -> RoleDef:
    """The role as the database holds it: what the agents run."""
    stored = ("avatar_family", "tools", "mcp_servers", "budget", "rule_sets", "context", "gates")
    plain = ("id", "name", "label", "band_name", "status", "created_by", "worker", "model", "purpose", "mode", "prompt")
    return RoleDef(**{k: row[k] for k in plain}, **{k: json.loads(row[k]) for k in stored})


def _more(role: RoleDef, than: RoleDef, who: str) -> list[str]:
    """What `role` may do that `than` may not."""
    why = []
    if more := sorted(set(role.tools.allow) - set(than.tools.allow)):
        why.append(f"allows tools {who} does not have: {', '.join(more)}")
    if dropped := sorted(set(than.tools.deny) - set(role.tools.deny)):
        why.append(f"drops deny rules of {who}: {', '.join(dropped)}")
    if dropped := sorted(set(than.rule_sets) - set(role.rule_sets)):
        why.append(f"drops rule sets of {who}: {', '.join(dropped)}")
    if more := sorted(set(role.mcp_servers) - set(than.mcp_servers)):
        why.append(f"adds MCP servers {who} does not have: {', '.join(more)}")
    if role.mode == "build" and than.mode != "build":
        why.append(f"builds, {who} only plans")
    mine = {**than.budget.model_dump(), "max_sessions_per_task": than.context.max_sessions_per_task}
    theirs = {**role.budget.model_dump(), "max_sessions_per_task": role.context.max_sessions_per_task}
    for key, value in theirs.items():  # no limit is the most there is
        if mine[key] is not None and (value is None or value > mine[key]):
            why.append(f"raises {key} of {who} from {mine[key]:g} to {'no limit' if value is None else f'{value:g}'}")
    return why


def _rights(conn: sqlite3.Connection, pid: str, agent_id: str) -> RoleDef | None:
    """What the agent may do: its role with its own settings on top, as a run starts it."""
    from moshpit.runs.manager import resolve_setup  # the run manager imports the flow, which imports this module
    agent = conn.execute("SELECT * FROM agent WHERE project_id = ? AND id = ?", (pid, agent_id)).fetchone()
    row = agent and conn.execute("SELECT * FROM role WHERE project_id = ? AND id = ?", (pid, agent["role_id"])).fetchone()
    if not row:
        return None
    return RoleDef.model_validate({**_from_row(row).model_dump(), **resolve_setup(dict(row), dict(agent))})


def _text_goes(old: str, new: str) -> str:
    """Where project text goes after a change of the model, when that moves. The model alone decides it."""
    before, after = ((found := models.parse(m)) and found[0] for m in (old, new))
    if before == after:
        return ""
    return f": project text then goes to {f'the endpoint {after}' if after else 'the Claude provider'}"


def needs_person(conn: sqlite3.Connection, pid: str, agent_id: str, role: RoleDef) -> list[str]:
    """Why only a person may approve this role for this proposing agent; empty when the gate rules decide."""
    if not (own := _rights(conn, pid, agent_id)):
        return ["the proposing agent has no role to compare with"]
    why = _more(role, own, "the proposer")
    if row := conn.execute("SELECT * FROM role WHERE project_id = ? AND id = ?", (pid, role.id)).fetchone():
        now = _from_row(row)  # a change: also against the role itself, so two small steps gain nothing
        why += _more(role, now, "the role now")
        if now.status != "active":
            why.append(f"makes a {now.status} role active")
        if role.model != now.model:  # also for a cheaper one: the person in charge picks the model
            why.append(f"changes the model from {now.model} to {role.model}{_text_goes(now.model, role.model)}")
        if role.worker != now.worker:
            why.append(f"changes the worker type from {now.worker} to {role.worker}")
    lead = conn.execute("SELECT lead_role FROM project WHERE id = ?", (pid,)).fetchone()[0]
    shipped = {f.name.removesuffix(".md") for f in resources.files("moshpit").joinpath("template", "default", "roles").iterdir()}
    if role.id == lead or role.id in shipped:
        why.append(f"moshpit gives the role id {role.id} rights of its own")
    return why


def _current(conn: sqlite3.Connection, pid: str, oid: str, text: str | None) -> RoleDef | None:
    """The role in the file, only when the database holds the same: else an approval would also bring in settings that
    the difference does not show."""
    try:
        file = None if text is None else _parse(text)
    except (IndexError, TypeError, ValueError, yaml.YAMLError):
        raise GateError(409, "ROLE_UNREADABLE", f"{_rel(oid)} is damaged. Repair it in the project repo.") from None
    row = conn.execute("SELECT * FROM role WHERE project_id = ? AND id = ?", (pid, oid)).fetchone()
    seen = None if file is None else file.model_copy(update=dict(eval_command=None, prompt=prompt_edit._lines(file.prompt)))
    held = None if row is None else _from_row(row)
    if seen != (held and held.model_copy(update={"prompt": prompt_edit._lines(held.prompt)})):
        raise GateError(409, "ROLE_NOT_SYNCED", f"{_rel(oid)} and the loaded role differ. A person first runs "
                                                "`moshpit init <project folder>`, which reads the files again.")
    return file


def _limits(role: RoleDef) -> None:
    """A run reads a limit of 0 as none, so a limit is a number above 0 or is left out."""
    limits = {**role.budget.model_dump(), "max_sessions_per_task": role.context.max_sessions_per_task}
    for key, value in limits.items():
        if value is not None and not (math.isfinite(value) and value > 0):
            raise _bad(f"{key}: give a number above 0, or leave it out")
    for key in ("warn_at", "handoff_at"):  # a part of the context window
        if not 0 < getattr(role.context, key) <= 1:
            raise _bad(f"{key}: give a number above 0 and at most 1")


def _model_runs(pid: str, role: RoleDef, data_dir: Path | str) -> None:
    if role.worker != "claude":  # a run refuses it (WORKER_UNSUPPORTED)
        raise _bad("worker: only claude can run; for a local model, give it as the model: local:<endpoint>/<model>")
    if not role.model.strip():
        raise _bad("model: name a model")
    try:
        ends = models.endpoints(data_dir, pid) if models.parse(role.model) else {}
        problem = models.check(role.model, role.id, ends)
    except ConfigError:
        problem = "the model settings of this computer cannot be read"
    if problem:
        raise _bad(f"model: {problem}")


def proposal(conn: sqlite3.Connection, pid: str, agent_id: str, fields: dict[str, Any],
             data_dir: Path | str) -> dict[str, Any]:
    """A checked role for the payload of a `role` gate. Writes nothing. For a role that exists, the given fields
    replace its fields. `base` is the hash of the file the proposal was made for."""
    project = prompt_edit._project(conn, pid)
    if not (own := _rights(conn, pid, agent_id)):
        raise GateError(404, "AGENT_NOT_FOUND", f"agent '{agent_id}' not found")
    try:  # the id names a file: check it before anything is read
        oid = RoleDef.model_validate({"id": fields.get("id"), "name": "x", "label": "x", "model": "x", "purpose": "x",
                                      "avatar_family": {"base": "x", "color": "x", "glyph": "x"}}).id
    except ValidationError:
        raise _bad("id: give a short name of small letters, digits and dashes") from None
    with REPO_LOCK:
        prompt_edit._on_main(project)
        old = _committed(Path(project["repo_path"]), oid)
    current = _current(conn, pid, oid, old)
    if current is None:
        now: dict[str, Any] = {
            "name": oid, "label": oid.upper(), "model": "sonnet", "budget": own.budget.model_dump(exclude_none=True),
            "avatar_family": {"base": "shield", "color": "cyan", "glyph": "server"},
            "tools": {"allow": [], "deny": own.tools.deny}, "rule_sets": own.rule_sets, "context": own.context.model_dump(),
            "created_by": f"agent:{agent_id}"}
        before: dict[str, Any] = {}
    else:
        now = before = current.model_dump(exclude_none=True)
    for key, unset in KEPT.items():
        if key in fields and fields[key] != before.get(key, unset):
            raise _bad(f"{key}: an agent cannot set it; a person writes it in {_rel(oid)}")
    try:
        role = RoleDef.model_validate({**now, **fields, "status": "active",
                                       "created_by": now.get("created_by", "moshpit")})
    except ValidationError as e:
        raise _bad("; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())[:500]) from None
    _rule_sets_exist(conn, pid, role)
    _limits(role)
    _model_runs(pid, role, data_dir)
    role = role.model_copy(update={"prompt": prompt_edit._lines(role.prompt)})
    text = _render(role)
    if not role.prompt:
        raise _bad("prompt: the text of a role must not be empty")
    for value in _strings(role.model_dump()):  # not the file text: YAML writes some characters as escapes
        if where := prompt_edit._hidden(value):  # control characters too: the one who decides must see all of it
            raise _bad(f"the role has a character nobody can see: {where}")
    if why := prompt_edit._unshowable(text):
        raise _bad(why)
    if _parse(text) != role:  # for example `---` inside a value: the loader would read another role
        raise _bad("the file would not read back as proposed; take `---` out of the settings")
    shown = "" if current is None else _render(current)  # so the difference holds real changes only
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
        synced = project["synced_commit"]  # it moves only when nothing under .moshpit waits for a sync
        idle = synced and git(repo, "diff", "--quiet", synced, "HEAD", "--", ".moshpit", check=False).returncode == 0
        if old != p["text"]:  # equal: an earlier save reached git and not the database
            if (None if old is None else hashlib.sha256(old.encode()).hexdigest()) != p["base"]:
                raise GateError(409, "ROLE_CHANGED", "The role file changed since the proposal, so it was not saved. "
                                                     "Reject it: the agent can propose again.")
            try:
                write_bytes_under(repo, FOLDER, f"{oid}.md", p["text"].encode())
                if commit_paths(repo, [rel], f"Save role {oid}") is None:
                    raise GateError(409, "NOTHING_COMMITTED", "git saw no change")
                if head_blob(repo, rel) != p["text"].encode():  # written over, or changed by git on the way in
                    raise GateError(409, "NOT_AS_APPROVED", f"the commit does not hold the approved text; look at {rel}")
            except Exception as e:
                restore_file(repo, rel, None if old is None else old.encode())  # never raises
                raise GateError(409, "ROLE_NOT_SAVED", f"Saving failed: {clean_error(e, repo)}") from None
        commit = branch_sha(repo, project["main_branch"])
        if idle:
            conn.execute("UPDATE project SET synced_commit = ? WHERE id = ?", (commit, pid))
        conn.execute("DELETE FROM role WHERE project_id = ? AND id = ?", (pid, oid))
        add_role_row(conn, pid, role, db.now())
    audit.record(conn, pid, "saved role", "role", oid,
                 {"file": rel, "commit": commit, "approval": a["id"], "proposed_by": a["agent_id"]},
                 actor_type=actor_type, actor_id=actor_id)
