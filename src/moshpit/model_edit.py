"""A person changes the model of one agent: `setup.model` of its file, committed to the project repo.

Only a person decides: the route here takes the moshpit page only, and the other caller is the person's accept of a
review's proposal (appraisal_decide). No agent tool, gate or autonomy setting reaches either. The model says where the
project's text goes, so it must be one of the seat names or a model of a listed endpoint. As in prompt_edit, the file
must be what HEAD on main holds, the text below the front matter stays, and only this agent's row is refreshed."""

import contextlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from moshpit import agent_view, audit, db, models, prompt_edit, safe_yaml
from moshpit.flow.gitio import (REPO_LOCK, GitReadError, branch_sha, clean_error, commit_paths, git, head_blob,
                                 restore_file)
from moshpit.fs_routes import refuse_unless_operator_ui
from moshpit.gates.errors import GateError
from moshpit.integrations.config import ConfigError
from moshpit.loader import AgentDef
from moshpit.privacy import secret_line
from moshpit.safe_read import ReadError, read_bytes_under, write_bytes_under

FOLDER = (".moshpit", "agents")
ALLOWED = re.compile(r"haiku|sonnet|opus|local:[A-Za-z0-9._-]+/[A-Za-z0-9._:/-]+")
MAX_MODEL = 100

router = APIRouter(prefix="/v1/projects/{pid}/agents/{aid}/model")


def _checked(data_dir: Path | str | None, pid: str, role_id: str, model: str) -> None:
    problem: str | None
    if len(model) > MAX_MODEL or not ALLOWED.fullmatch(model) or secret_line(model):
        problem = "The model is haiku, sonnet, opus or local:<endpoint>/<model>."
    else:
        try:
            eps = models.endpoints(data_dir, pid) if models.parse(model) else {}
            problem = models.check(model, role_id, eps)
        except ConfigError as e:
            problem = e.message
    if problem:
        raise GateError(422, "MODEL_REFUSED", problem)


def _read(repo: Path, aid: str) -> tuple[bytes, dict[str, Any], str]:
    """The agent file as it is committed: (bytes, front matter, the text after it, untouched)."""
    rel = f".moshpit/agents/{aid}.md"
    try:
        raw = read_bytes_under(repo, FOLDER, f"{aid}.md")
        parts = raw.decode("utf-8").split("---", 2)
        committed = head_blob(repo, rel)
        if parts[0] or len(parts) < 3:
            raise ValueError
        meta = safe_yaml.read(parts[1])
        AgentDef(**{**meta, "prompt_additions": parts[2]})
        if meta["id"] != aid:
            raise ValueError
    except (ReadError, GitReadError, ValueError, TypeError, KeyError, yaml.YAMLError, ValidationError):
        raise GateError(409, "AGENT_UNREADABLE", f"{rel} is missing, damaged or a link. Repair it in the project repo.") from None
    if raw != committed:
        raise GateError(409, "AGENT_UNCOMMITTED", f"{rel} has changes that are not committed. Commit or drop them in "
                                                  "the project repo first.")
    return raw, meta, parts[2]


def _reads_back(text: str, meta: dict[str, Any]) -> None:
    """An escaped `---` in a value is written plain, and the loader would end the front matter there."""
    try:
        same = safe_yaml.read(text.split("---", 2)[1]) == meta
    except safe_yaml.Unreadable:
        same = False
    if not same:
        raise GateError(409, "MODEL_NOT_SAVED", "Saving failed: the file would not read back the same. Take `---` out "
                                                "of its front matter.")


def _synced(repo: Path, old: str, new: str, rel: str, before: bytes) -> str:
    """`synced_commit` moves only when this change of this file is all that differs in the definition."""
    names = git(repo, "diff", "--name-only", "--no-renames", old, new, "--", ".moshpit", check=False)
    was = git(repo, "show", f"{old}:{rel}", check=False)
    same = set(names.stdout.splitlines()) <= {rel} and was.stdout.encode() == before
    return new if same else old


def set_model(c: sqlite3.Connection, project: sqlite3.Row, aid: str, model: str | None, data_dir: Path | str | None,
              *, actor_id: str, review: str | None = None) -> None:
    """Write, commit and audit. None takes the agent's own setting away: it follows its role again. A caller with an
    open write transaction keeps it and commits. When the database fails after the git commit, the same call loads it."""
    pid, repo, rel = project["id"], Path(project["repo_path"]), f".moshpit/agents/{aid}.md"
    own = not c.in_transaction
    if own:
        db.begin_write(c)
    try:
        row = c.execute("SELECT a.role_id, a.def_status, a.setup, a.model, r.model AS role_model FROM agent a JOIN role r"
                        " ON r.project_id = a.project_id AND r.id = a.role_id WHERE a.project_id = ? AND a.id = ?",
                        (pid, aid)).fetchone()
        if not row:
            raise GateError(404, "AGENT_NOT_FOUND", f"agent '{aid}' not found")
        if row["def_status"] == "retired":
            raise GateError(409, "AGENT_GONE", f"Agent {aid} is retired.")
        if model is not None:
            _checked(data_dir, pid, row["role_id"], model)
        with REPO_LOCK:
            prompt_edit._on_main(project)
            raw, meta, rest = _read(repo, aid)
            setup = dict(meta.get("setup") or {})
            was = setup.get("model")
            stored = json.loads(row["setup"] or "{}")
            if was == model == stored.get("model") and row["model"] is None:
                raise GateError(409, "MODEL_SAME", f"Agent {aid} already has that model.")
            if was == model:  # the file holds it, the database does not
                commit = branch_sha(repo, project["main_branch"])
            else:
                setup.pop("model", None)
                meta["setup"] = {**setup, **({"model": model} if model else {})}
                text = f"---\n{yaml.safe_dump(meta, sort_keys=False, allow_unicode=True)}---{rest}"
                _reads_back(text, meta)
                try:
                    write_bytes_under(repo, FOLDER, f"{aid}.md", text.encode())
                    made = commit_paths(repo, [rel], f"Change the model of agent {aid}")
                    if made is None:
                        raise GateError(409, "NOTHING_COMMITTED", "git saw no change")
                    commit = made
                except Exception as e:
                    restore_file(repo, rel, raw)  # never raises
                    raise GateError(409, "MODEL_NOT_SAVED", f"Saving failed: {clean_error(e, repo)}") from None
            synced = c.execute("SELECT synced_commit FROM project WHERE id = ?", (pid,)).fetchone()[0]
            if synced:
                synced = _synced(repo, synced, commit, rel, raw)
            stored.pop("model", None)
            # the row's own model column (a lead hand-off writes it) would hide the file's
            c.execute("UPDATE agent SET setup = ?, model = NULL WHERE project_id = ? AND id = ?",
                      (json.dumps({**stored, **({"model": model} if model else {})}), pid, aid))
            c.execute("UPDATE project SET synced_commit = ? WHERE id = ?", (synced, pid))
            audit.record(c, pid, "changed model", "agent", aid,
                         {"from": row["model"] or was or row["role_model"], "to": model or row["role_model"],
                          "file": rel, "commit": commit, **({"appraisal": review} if review else {})},
                         actor_id=actor_id)
        if own:
            c.commit()
    except BaseException:
        if own:
            c.rollback()
        raise


class Change(BaseModel):
    model: str | None  # None: the role's model


@router.put("", response_model=None)
def put_model(pid: str, aid: str, body: Change, request: Request) -> dict[str, Any] | JSONResponse:
    """Answers with the new view of the agent."""
    if refused := refuse_unless_operator_ui(request):
        return refused
    data_dir = request.app.state.runs.data_dir
    with contextlib.closing(db.connect(request.app.state.db_path)) as c:
        project = prompt_edit._project(c, pid)
        set_model(c, project, aid, body.model, data_dir, actor_id=request.app.state.actor)
        return agent_view.detail(c, data_dir, project, aid) or {}
