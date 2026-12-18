"""The forge flow's pull request step, in the flow layer: call the adapter, then store the result on the task.

The adapter makes the network call and writes its audit row. This module writes the task columns, inside a short DB
write transaction that starts after the network call is over, never across it."""

import sqlite3

from moshpit import db
from moshpit.integrations import forge, forge_config

PR_FAILED = "pr_failed"
_BEFORE_OPEN = (None, "pending", "pushed")  # states that move to pr_open; a later state is never moved back


def _write(conn: sqlite3.Connection, project: dict, task: dict, sql_set: str, args: tuple) -> None:
    if conn.in_transaction:
        conn.commit()
    db.begin_write(conn)
    try:
        conn.execute(f"UPDATE task SET {sql_set} WHERE project_id = ? AND id = ?", (*args, project["id"], task["id"]))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _mode(conn, project: dict) -> forge_config.ForgeMode:
    mode = forge_config.forge_mode(conn, project)
    forge_config.note_state(conn, project, mode)
    return mode


def _off(mode: forge_config.ForgeMode) -> dict:
    return {"ok": False, "kind": "off", "reason": mode.reason}


def _fresh(conn, project: dict, task: dict) -> dict:
    row = conn.execute("SELECT * FROM task WHERE project_id = ? AND id = ?", (project["id"], task["id"])).fetchone()
    return dict(row) if row else task


def ensure_pr(conn: sqlite3.Connection, project: dict, task: dict, *, runner=forge.default_runner,
              criteria: list[str] | None = None) -> dict:
    """Find or create the task's pull request (a draft when it is created) and store it on the task:
    pr_number, pr_url and forge_state 'pr_open', or forge_error 'pr_failed'. Never raises on a forge problem."""
    mode = _mode(conn, project)
    if not mode.on or mode.config is None:
        return _off(mode)
    out = forge.open_pr(conn, project, task, mode.config, runner=runner, criteria=criteria)
    cur = _fresh(conn, project, task)
    if not out["ok"]:
        _write(conn, project, task, "forge_error = ?", (PR_FAILED,))
        return out
    state = "pr_open" if cur.get("forge_state") in _BEFORE_OPEN else cur["forge_state"]
    err = None if cur.get("forge_error") == PR_FAILED else cur.get("forge_error")
    _write(conn, project, task, "pr_number = ?, pr_url = ?, forge_state = ?, forge_error = ?",
           (out["number"], out["url"], state, err))
    return out


def mark_pr_ready(conn: sqlite3.Connection, project: dict, task: dict, *, runner=forge.default_runner) -> dict:
    """Take the task's pull request out of draft; forge_state becomes 'pr_ready', or forge_error 'pr_failed'."""
    mode = _mode(conn, project)
    if not mode.on or mode.config is None:
        return _off(mode)
    cur = _fresh(conn, project, task)
    if not cur.get("pr_number"):
        return {"ok": False, "kind": "no_pr", "reason": "the task has no pull request yet"}
    out = forge.mark_ready(conn, project, task, mode.config, int(cur["pr_number"]), runner=runner)
    if not out["ok"]:
        _write(conn, project, task, "forge_error = ?", (PR_FAILED,))
        return out
    err = None if cur.get("forge_error") == PR_FAILED else cur.get("forge_error")
    _write(conn, project, task, "forge_state = ?, forge_error = ?", ("pr_ready", err))
    return out
