"""The forge flow's pull request step, in the flow layer: call the adapter, then store the result on the task.

The adapter makes the network call and writes its audit row. This module writes the task columns, inside a short DB
write transaction that starts after the network call is over, never across it. Every write is one conditional UPDATE
on the states it may start from, so a concurrent writer's later state is never moved back."""

import json
import sqlite3
import threading

from moshpit import audit, db
from moshpit.flow import pr_text
from moshpit.integrations import config, forge, forge_config, task_push

PR_FAILED = "pr_failed"
ACTION = "forge pr"  # the audit action of every step
STOPPED = "stopped: "  # how the reason of a step starts that a stop held back
AGAIN = "The next push of this task tries again."
READY_AGAIN = "The next push or merge gate of this task tries again."
# The closed sets of the forge spec (task columns forge_state and forge_error).
FORGE_STATES = ("pending", "pushed", "pr_open", "pr_ready", "merging", "merged_on_forge", "synced")
FORGE_ERRORS = ("push_failed", "pr_failed", "merge_refused", "merge_failed", "sync_failed", "not_approved")
_OPEN_FROM = (None, "pending", "pushed", "pr_open")  # ensure_pr: a later state is never moved back
_READY_FROM = ("pr_open", "pr_ready")  # mark_pr_ready


def _write(conn: sqlite3.Connection, project: dict, task: dict, values: dict, prior: tuple, *,
           clear_pr_failed: bool = False) -> bool:
    """UPDATE the task's forge columns where forge_state is one of `prior` (None means NULL). True when a row
    changed. `clear_pr_failed` empties forge_error only if it is pr_failed, inside the same statement.
    The caller holds no transaction (checked at entry of the public functions)."""
    state, error = values.get("forge_state"), values.get("forge_error")
    if state is not None and state not in FORGE_STATES:
        raise ValueError(f"forge_state {state!r} is not one of {FORGE_STATES}")
    if error is not None and error not in FORGE_ERRORS:
        raise ValueError(f"forge_error {error!r} is not one of {FORGE_ERRORS}")
    sets = [f"{col} = ?" for col in values]
    args: list = list(values.values())
    if clear_pr_failed:
        sets.append("forge_error = CASE WHEN forge_error = ? THEN NULL ELSE forge_error END")
        args.append(PR_FAILED)
    named = [s for s in prior if s is not None]
    cond = f"forge_state IN ({', '.join('?' * len(named))})" if named else "0"
    if None in prior:
        cond = f"({cond} OR forge_state IS NULL)"
    db.begin_write(conn)
    try:
        cur = conn.execute(f"UPDATE task SET {', '.join(sets)} WHERE project_id = ? AND id = ? AND {cond}",
                           (*args, project["id"], task["id"], *named))
        conn.commit()
        return cur.rowcount > 0
    except BaseException:
        conn.rollback()
        raise


def _mode(conn, project: dict) -> forge_config.ForgeMode:
    mode = forge_config.forge_mode(conn, project)
    forge_config.note_state(conn, project, mode)
    return mode


def _off(mode: forge_config.ForgeMode) -> dict:
    return {"ok": False, "kind": "off", "reason": mode.reason}


def _busy() -> dict:
    return {"ok": False, "kind": "in_transaction",
            "reason": "called inside an open database transaction; commit or roll back first"}


def _fresh(conn, project: dict, task: dict) -> dict:
    row = conn.execute("SELECT * FROM task WHERE project_id = ? AND id = ?", (project["id"], task["id"])).fetchone()
    return dict(row) if row else task


def ensure_pr(conn: sqlite3.Connection, project: dict, task: dict, *, runner=forge.default_runner,
              criteria: list[str] | None = None, about: str = "") -> dict:
    """Find or create the task's pull request (a draft when it is created) and store it on the task:
    pr_number, pr_url and forge_state 'pr_open', or forge_error 'pr_failed'. Never raises on a forge problem.
    Refuses (kind in_transaction) when the caller has a transaction open."""
    if conn.in_transaction:
        return _busy()
    mode = _mode(conn, project)
    if not mode.on or mode.config is None:
        return _off(mode)
    out = forge.open_pr(conn, project, task, mode.config, runner=runner, criteria=criteria, about=about)
    if not out["ok"]:
        if out["kind"] != "in_transaction":
            _write(conn, project, task, {"forge_error": PR_FAILED}, _OPEN_FROM)
        return out
    _write(conn, project, task, {"pr_number": out["number"], "pr_url": out["url"], "forge_state": "pr_open"},
           _OPEN_FROM, clear_pr_failed=True)
    return out


def _wanted(conn: sqlite3.Connection, project: dict, *, if_autonomous: bool = False) -> forge_config.ForgeMode | None:
    """The forge mode of a project whose pushed tasks get a pull request: autonomous mode, the push on, GitHub. Else None.
    `if_autonomous`: what it would be in autonomous mode, only for a text."""
    pid = project["id"]
    if not task_push.is_on(conn, pid, if_autonomous=if_autonomous):
        return None
    push = config.section(config.data_dir_of(conn), pid, "push") or {}
    if (forge_config.split_remote(str(push.get("remote") or "")) or ("",))[0] != "github.com":
        return None
    return forge_config.forge_mode(conn, project)


def gets_pr(conn: sqlite3.Connection, project: dict) -> bool | None:
    """Should a task of this project get a pull request now? False only when the settings clearly say no: supervised, no
    forge section, nothing to push to or not to GitHub, or the push switched off. None when nobody can tell: the file or
    the push section is wrong. True also with a forge section that is wrong or not approved: somebody wants one."""
    pid = project["id"]
    row = conn.execute("SELECT autonomy FROM project WHERE id = ?", (pid,)).fetchone()
    if row is None or row["autonomy"] == "supervised":
        return False if row else None
    try:
        entry = config.project_strict(config.data_dir_of(conn), pid) or {}
    except config.ConfigError:
        return None
    push = entry.get("push")
    if entry.get("forge") is None or push is None:
        return False
    if not isinstance(push, dict):
        return None
    remote = push.get("remote")
    parts = forge_config.split_remote(str(remote)) if remote else None
    if not remote or parts and parts[0] != "github.com" or push.get("task_branches") is False:
        return False
    return True if _wanted(conn, project) is not None else None


def open_after_push(conn: sqlite3.Connection, project: dict, task_id: str, *, run_id: str, sha: str,
                    runner=forge.default_runner, stopping: threading.Event | None = None,
                    merges_on_github: bool = False) -> dict | None:
    """Open the task's pull request once its commit `sha` is on the server. None when there is nothing to do: not wanted,
    not set up (`waiting` says so), or the task has one, also one that a person closed. An open one says again what is in
    it (`pr_text`); a failure of that is only in the audit log, and the next push tries again. Asked again before each call: a
    stop lets nothing more leave. A commit that adds nothing to main waits for the task's first one: GitHub refuses it."""
    mode, task = _wanted(conn, project), _fresh(conn, project, {"id": task_id})
    if mode is None or not mode.on or mode.config is None:
        return None
    if task_push.why_not(conn, project["id"], task_id, run_id, sha, stopping):
        return None

    def ask() -> None:
        if why := task_push.why_not(conn, project["id"], task_id, run_id, sha, stopping):
            raise forge.ForgeError(STOPPED + why)
    server_main = task_push.server_main(conn, project["id"], task_id, sha)
    if number := task.get("pr_number"):
        if about := pr_text.part(conn, project, sha, server_main):
            forge.change_text(conn, project, task, mode.config, int(number), about,
                              lambda body: pr_text.replaced(body, about), runner=forge.asked_first(runner, ask))
        return None
    if task_push.adds_nothing(conn, project, task, sha, stopping):
        if _last(conn, project["id"], task_id).get("empty") == sha:
            return None
        why = "the task has no commit of its own yet"
        audit.record(conn, project["id"], ACTION, "task", task_id, {"task": task_id, "step": "create", "outcome": "skipped",
                     "reason": why, "empty": sha}, actor_type="moshpit", actor_id="moshpit")
        conn.commit()
        return {"ok": False, "kind": "empty", "reason": why}  # the page changes: the caller tells it
    if merges_on_github:  # before the call: with a pull request there, the task never merges here
        conn.execute("UPDATE task SET merges_on_github = 1 WHERE project_id = ? AND id = ?", (project["id"], task_id))
        conn.commit()
    return ensure_pr(conn, project, task, runner=forge.asked_first(runner, ask),
                     about=pr_text.part(conn, project, sha, server_main))


def ready_for_review(conn: sqlite3.Connection, project: dict, task_id: str, *, runner=forge.default_runner,
                     reopened: bool = False) -> dict | None:
    """Take the task's pull request out of draft once its merge gate opened and GitHub has the commit of that gate. None when
    there is nothing to do, also while the task has no pull request or its push failed: the step after the push asks again.
    A pull request that is closed there is not asked for again, except with `reopened`: then a person may have opened it
    again, and GitHub refuses the call if not. Raises forge.Stopped when `runner` does."""
    mode, task = _wanted(conn, project), _fresh(conn, project, {"id": task_id})
    if mode is None or not mode.on or task.get("forge_state") != "pr_open" or task["status"] != "review":
        return None
    if (task_id, _gate_commit(conn, project["id"], task_id)) not in task_push.pushed(conn, project["id"]):
        return None
    if not reopened and task["forge_error"] == PR_FAILED and _last(conn, project["id"], task_id).get("reason") == forge.CLOSED:
        return None
    return mark_pr_ready(conn, project, task, runner=runner)


def draft_again(conn: sqlite3.Connection, project: dict, task_id: str, *, runner=forge.default_runner) -> dict | None:
    """Put the ready pull request of a task that a builder works on again back to draft. The task is at 'pr_open' before
    the call, so the next merge gate takes it out of draft whatever GitHub did. Raises forge.Stopped when `runner` does."""
    mode, task = _wanted(conn, project), _fresh(conn, project, {"id": task_id})
    if mode is None or not mode.on or mode.config is None or task.get("status") != "building" or not task.get("pr_number"):
        return None
    if not _write(conn, project, task, {"forge_state": "pr_open"}, ("pr_ready",)):
        return None
    return forge.mark_draft(conn, project, task, mode.config, int(task["pr_number"]), runner=runner)


def _gate_commit(conn: sqlite3.Connection, pid: str, task_id: str) -> str | None:
    """The commit that the task's merge gate is for, while that gate is open or approved."""
    gate = conn.execute("SELECT status, json_extract(payload, '$.head') AS head FROM approval WHERE project_id = ?"
                        " AND task_id = ? AND gate = 'merge' ORDER BY rowid DESC LIMIT 1", (pid, task_id)).fetchone()
    return gate["head"] if gate and gate["status"] in ("open", "approved") else None


def _last(conn: sqlite3.Connection, pid: str, task_id: str) -> dict:
    """The last audit row of the task's pull request step."""
    row = conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND action = ? AND object_id = ?"
                       " ORDER BY id DESC LIMIT 1", (pid, ACTION, task_id)).fetchone()
    return json.loads(row["detail"]) if row else {}


def _failure(reason: str, step: str = "open it", again: str = AGAIN) -> str:
    """The end of the page's sentence for a failed step. Only a reason moshpit wrote is shown as it is; the audit row keeps
    the others."""
    if reason.startswith(STOPPED):  # it says itself when it goes on
        return f": {reason.removeprefix(STOPPED)}"
    if reason.startswith((forge.CREDENTIAL, forge.TOKEN_REFUSED)):
        why = reason
    elif reason.startswith("gh "):
        status = forge.http_status(reason)
        why = f"GitHub did not do it (HTTP {status})" if status else "GitHub did not do it"
    elif reason.startswith("TimeoutExpired:"):
        why = "GitHub did not answer in time"
    elif reason.startswith("FileNotFoundError:"):
        why = "moshpit could not start `gh`; is it installed?"
    else:
        why = f"moshpit could not {step}; the audit log says why"
    return f": {why}. {again}"


def _still_draft(conn: sqlite3.Connection, pid: str, task: dict, last: dict, pushed: str) -> str:
    """Why the pull request did not leave draft although it was tried, or although the merge gate is open. Else ""."""
    if task["forge_error"] == PR_FAILED:
        if last.get("reason") == forge.CLOSED:
            return "The pull request is closed on GitHub. moshpit does not open another one or change this one. If you open it again, mark it ready there."
        return f"The pull request is still a draft{_failure(last.get('reason') or '', 'mark it ready', READY_AGAIN)}"
    if _gate_commit(conn, pid, task["id"]) in (None, pushed):
        return ""
    return f"The pull request is still a draft: the commit at the merge gate is not on GitHub yet. {READY_AGAIN}"


SUPERVISED_NOTE = "No pull requests in supervised mode. Switch to autonomous on the Gates page."


def supervised_note(conn: sqlite3.Connection, project: dict) -> str | None:
    """For the project page: a supervised project opens no pull request, though its push and forge sections
    are complete and name GitHub. The key file, the host key and the push mirror are not looked at: in autonomous mode
    `waiting` names what is missing."""
    if project["autonomy"] != "supervised":
        return None
    mode = _wanted(conn, project, if_autonomous=True)
    return SUPERVISED_NOTE if mode and mode.on else None


def waiting(conn: sqlite3.Connection, project: dict) -> list[dict]:
    """For the project page: the task work that is not on the server, and the pushed tasks with no pull request or with one
    that could not leave draft, each with the reason. An entry with no task id says what the setup misses."""
    pid = project["id"]
    out = task_push.not_pushed(conn, pid)
    if any(not n["id"] for n in out) or (mode := _wanted(conn, project)) is None:
        return out
    if not mode.on:
        why = mode.reason
        if mode.code == "not_approved":
            why = f"Missing: approved: {{by, at}} in the forge section of {config.FILE}."
        elif mode.code == "absent":
            why = (f"Missing: a forge section in {config.FILE} with kind: github, host: github.com, the name of a token "
                   "file and approved: {by, at}.")
        return [*out, {"id": "", "title": "Pull requests are not opened yet", "text": why}]
    for tid, sha in task_push.pushed(conn, pid):
        task, last = _fresh(conn, project, {"id": tid}), _last(conn, pid, tid)
        if not task["pr_number"] and last.get("empty") != sha:
            why = _failure(last.get("reason") or "") if task["forge_error"] == PR_FAILED else f". {AGAIN}"
            out.append({"id": tid, "title": task["title"], "text": f"No pull request yet{why}"})
        elif task["forge_state"] == "pr_open" and (why := _still_draft(conn, pid, task, last, sha)):
            out.append({"id": tid, "title": task["title"], "text": why})
    return out


def mark_pr_ready(conn: sqlite3.Connection, project: dict, task: dict, *, runner=forge.default_runner) -> dict:
    """Take the task's pull request out of draft; forge_state becomes 'pr_ready', or forge_error 'pr_failed'.
    Only a task at pr_open or pr_ready is touched. Refuses when the caller has a transaction open."""
    if conn.in_transaction:
        return _busy()
    mode = _mode(conn, project)
    if not mode.on or mode.config is None:
        return _off(mode)
    cur = _fresh(conn, project, task)
    if not cur.get("pr_number"):
        return {"ok": False, "kind": "no_pr", "reason": "the task has no pull request yet"}
    if cur.get("forge_state") not in _READY_FROM:
        return {"ok": False, "kind": "wrong_state",
                "reason": f"the task is at {cur.get('forge_state')}, not pr_open or pr_ready"}
    out = forge.mark_ready(conn, project, task, mode.config, int(cur["pr_number"]), runner=runner)
    if not out["ok"]:
        if out["kind"] != "in_transaction":
            _write(conn, project, task, {"forge_error": PR_FAILED}, _READY_FROM)
        return out
    _write(conn, project, task, {"forge_state": "pr_ready"}, _READY_FROM, clear_pr_failed=True)
    return out
