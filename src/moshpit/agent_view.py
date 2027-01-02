"""One agent's configuration and prompt, for the person at the UI. Read only.

Every text that comes from a project file is cleaned with `privacy.safe_text` before it leaves. The answer is built
field by field, so a new column of a table is not shown until someone adds it here."""

import os
import sqlite3
from pathlib import Path
from typing import Any

from moshpit import models
from moshpit.flow import project_rules
from moshpit.integrations.config import ConfigError
from moshpit.privacy import TEXT_CAP, safe_text
from moshpit.runs import merge_commands
from moshpit.runs.manager import resolve_setup, rule_bodies, system_append

TEXT_MAX = TEXT_CAP  # of one text field; a role or rule file has no size limit of its own
CUT = "(cut: too long to show)"
LIMIT_KEYS = ("max_turns", "usd_per_task", "gpu_hours_per_task", "warn_at", "handoff_at", "max_sessions_per_task")


def _clean(text: str) -> str:
    """Secrets and paths hidden. A long text is cut at a line end first, so no half of a key is left."""
    if len(text) <= TEXT_MAX:
        return safe_text(text, secrets=True)
    head = text[:TEXT_MAX]
    return safe_text(head[:head.rfind("\n") + 1], secrets=True) + CUT


def _seat(data_dir: Path | str | None, pid: str, model: str | None) -> str:
    """What a run is paid with. Never a user, a config folder or a key."""
    local = models.parse(model)
    if local:
        return f"Local model on {_clean(local[0])}"
    try:
        mode = models.auth(data_dir, pid)[0]
    except ConfigError:
        return "unknown: integrations.yaml needs a fix"
    return "API key" if mode == "api_key" else "Claude seat"


def _worktree(conn: sqlite3.Connection, pid: str, repo: str, task_id: str | None) -> dict[str, Any] | None:
    task = conn.execute("SELECT * FROM task WHERE project_id = ? AND id = ?", (pid, task_id)).fetchone() \
        if task_id else None
    if not task:
        return None
    path = None
    if task["worktree_path"]:
        path = os.path.relpath(task["worktree_path"], repo)
        if path.startswith(".."):  # outside the repo: the folder name only
            path = Path(task["worktree_path"]).name
    return {"task_id": task_id, "branch": _clean(task["branch"]), "path": path and _clean(path)}


def detail(conn: sqlite3.Connection, data_dir: Path | str | None, project: sqlite3.Row,
           agent_id: str) -> dict[str, Any] | None:
    """None when the project has no such agent."""
    pid = project["id"]
    row = conn.execute("SELECT * FROM agent WHERE project_id = ? AND id = ?", (pid, agent_id)).fetchone()
    if not row:
        return None
    agent = dict(row)
    role = dict(conn.execute("SELECT * FROM role WHERE project_id = ? AND id = ?", (pid, agent["role_id"])).fetchone())
    setup = resolve_setup(role, agent)
    rules = rule_bodies(conn, pid, setup["rule_sets"]) + project_rules.bodies(conn, pid, role["id"])
    run = conn.execute("SELECT * FROM run WHERE project_id = ? AND agent_id = ? ORDER BY created_at DESC, rowid DESC"
                       " LIMIT 1", (pid, agent_id)).fetchone()
    limits = {**setup["budget"], **setup["context"]}
    return {
        "id": agent_id,
        "stage_name": _clean(agent["stage_name"]),
        "status": agent["def_status"],
        # the live step, as the crew card shows it: the card cuts it to two lines, the dialog shows all of it
        "step": _clean(agent["step"]) if agent["step"] else None,
        "role": {"id": role["id"], "name": _clean(role["name"]), "purpose": _clean(role["purpose"]),
                 "model": _clean(role["model"])},
        "model": _clean(setup["model"]),
        "seat": _seat(data_dir, pid, setup["model"]),
        "mode": setup["mode"],
        "tools": {**{k: [_clean(t) for t in setup["tools"].get(k, [])] for k in ("allow", "deny")},
                  # what the run of a task gets on top, from moshpit and not from the role file
                  "added": [_clean(t) for t in merge_commands.added(conn, pid, role["id"], setup["mode"],
                                                                    setup["tools"], project["main_branch"])]},
        "mcp_servers": [_clean(s) for s in setup["mcp_servers"]],
        "limits": {k: limits[k] for k in LIMIT_KEYS if limits.get(k) is not None},
        "worktree": _worktree(conn, pid, project["repo_path"], agent["task_id"]),
        "session": {"run_id": run["id"], "id": run["session_id"], "status": run["status"],
                    "started_at": run["started_at"], "ended_at": run["ended_at"]} if run else None,
        "prompt": {
            "role": _clean(role["prompt"]),
            "additions": _clean(agent["prompt_additions"]),
            "rules": [{"id": i, "body": _clean(body)} for i, body in rules],
            "system": _clean(system_append(role, agent, setup, rules)),
        },
    }
