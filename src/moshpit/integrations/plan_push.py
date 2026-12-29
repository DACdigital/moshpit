"""Push the plan branch `plan/<number>` to the server, from the project's mirror: the branch of a plan pull request.

The rules of the task push (`task_push`) hold: the switch, remote and key in integrations.yaml, no git-lfs, the scan for
credentials, never forced, and a person's stop. In addition:
- autonomous mode only: in supervised mode moshpit opens no pull request;
- `push.branches` must allow `plan/<number>`; with no value there, `plan/*` is allowed;
- a plan branch is made once. When the server has another commit under that name, or the branch moshpit pushed is gone,
  nothing is sent: the caller takes the next number.

The number is moshpit's; the commit is the caller's and is read from the project repo by its id."""

import logging
import sqlite3
import threading
from pathlib import Path

from moshpit import audit, branchname, db, gitsafe, mirror, mirror_import, mirror_remote, sandbox, stops
from moshpit.integrations import config, task_push
from moshpit.integrations.push import LFS_PROJECT
from moshpit.integrations.task_push import _Stop

log = logging.getLogger(__name__)

ACTION = "forge plan push"  # the audit action of every attempt
SERVER_STOPPED = "Not pushed: moshpit was stopped during the push"  # no retry of its own: the caller asks again
STOPPED = "Not pushed: the project is stopped or paused"
NO_HISTORY = "the commit for the plan branch shares no history with the main branch"


def _settings(conn: sqlite3.Connection, data_dir: Path | None, pid: str, branch: str) -> task_push._Settings | None:
    if not task_push._autonomous(conn, pid):
        return None
    try:
        return task_push._settings(conn, data_dir, pid, branch, unset="plan/*")
    except _Stop as e:
        if e.code != "BRANCH_NOT_ALLOWED":
            raise
        raise _Stop("refused", e.code, f"push.branches in {config.FILE} does not allow {branch}, so the plan files are "
                                       "not pushed") from None


def _may_leave(conn: sqlite3.Connection, pid: str, stopping: threading.Event | None) -> None:
    if stopping and stopping.is_set():
        raise _Stop("skipped", "SERVER_STOPPED", SERVER_STOPPED)
    if stops.holds_posts(conn, pid):
        raise _Stop("skipped", "STOPPED", STOPPED)


def _push(conn: sqlite3.Connection, project: dict, number: int, sha: str,
          stopping: threading.Event | None) -> tuple[str, str]:
    """The text of a push that worked, and the server's main. Everything else is a `_Stop` or a MirrorUnavailable."""
    pid, main, data_dir = project["id"], project["main_branch"], config.data_dir_of(conn)
    branch = branchname.plan_branch(number)
    if branch is None:
        raise _Stop("refused", "BAD_NUMBER", "the number of a plan branch must be a positive whole number")
    if not isinstance(sha, str) or not mirror_remote._SHA.match(sha):
        raise _Stop("refused", "BAD_COMMIT", "the plan branch needs a full commit id")
    settings = _settings(conn, data_dir, pid, branch)
    if settings is None or data_dir is None:
        raise _Stop("off", "OFF", "")
    ref = mirror_remote.plan_ref(number, main)
    at, net = (data_dir, pid, main), settings._asdict()
    _may_leave(conn, pid, stopping)
    if gitsafe.uses_lfs(project["repo_path"], main, sha):  # the mirror has only pointers
        raise _Stop("refused", "LFS_PROJECT", f"Not pushed: {LFS_PROJECT}.")
    with mirror.push_lock(data_dir, pid):
        mirror_import.import_plan(data_dir, pid, number, main, repo_path=project["repo_path"], sha=sha)
        m = mirror_remote.check_plan_ready(*at, number=number, sha=sha)
        try:
            server = mirror_remote.server_main(*at, **net)
        except mirror_remote.RemoteFailed as e:
            text = task_push._failed("the server's main branch could not be read", e)
            raise _Stop("refused", "SERVER_MAIN_UNREADABLE", text) from None
        task_push._scan(m, server.base, sha)
        there = mirror_remote.plan_on_server(*at, **net, number=number)
        if there == sha:
            note = _note(at, settings.remote, ref, sha)
            raise _Stop("skipped", "NO_NEW_COMMITS", f"the server already has this commit. {note}".strip(), server.sha)
        if there:
            raise _Stop("refused", "PLAN_BRANCH_TAKEN", f"the server already has a branch {branch} with another commit")
        if mirror_remote.pushed_sha(*at, remote=settings.remote, ref=ref):
            raise _Stop("refused", "BRANCH_DELETED", f"the branch {branch} was deleted on the server, so moshpit does "
                                                     "not push it again")

        def last_check() -> None:
            if _settings(conn, data_dir, pid, branch) != settings:
                raise _Stop("skipped", "SETTINGS_CHANGED", "the push settings changed while this push waited")
            _may_leave(conn, pid, stopping)
        try:
            mirror_remote.push_plan_ref(*at, **net, number=number, sha=sha, last_check=last_check)
        except mirror_remote.RemoteFailed:
            if not _server_has(at, net, number, sha):
                raise
        note = _note(at, settings.remote, ref, sha)
    return note, server.sha


def _note(at: tuple[Path, str, str], remote: str, ref: str, sha: str) -> str:
    """Record that the server has `sha` as `ref`. It has it either way, so a failure is only said: the text of it, or ""."""
    try:
        mirror_remote.set_pushed(*at, remote=remote, ref=ref, sha=sha)
    except mirror.MirrorUnavailable as e:
        return f"moshpit could not note this push: {mirror.MESSAGES[e.category]}."
    return ""


def _server_has(at: tuple[Path, str, str], net: dict, number: int, sha: str) -> bool:
    """After a push that failed: the server took the commit all the same."""
    try:
        return mirror_remote.plan_on_server(*at, **net, number=number) == sha
    except mirror.MirrorUnavailable:
        return False


def _end(e: Exception) -> _Stop:
    if isinstance(e, mirror.MirrorUnavailable):
        if e.category == "plan_is_main":
            return _Stop("refused", "PLAN_IS_MAIN", e.message)
        if e.category == "no_common_history":  # the mirror's own text speaks of a task branch
            return _Stop("refused", "NO_COMMON_HISTORY", NO_HISTORY)
    return task_push._end(e)


def push_plan(conn: sqlite3.Connection, project: dict, number: int, sha: str,
              stopping: threading.Event | None = None) -> dict:
    """Push the commit `sha` of the project repo as `plan/<number>`. Never raises. Once `stopping` is set, a git call or a
    wait for a lock ends and nothing new is sent.

    Returns {ok, outcome, code, text}, as `task_push.push_task_branch`. Every outcome but off writes one audit row. The
    caller holds no repo lock and no DB transaction: with a transaction open, nothing is pushed."""
    if conn.in_transaction:
        return {"ok": False, "outcome": "failed", "code": "IN_TRANSACTION",
                "text": "a database transaction is open; nothing was pushed"}
    try:
        with sandbox.stoppable(stopping or threading.Event()):
            text, main = _push(conn, project, number, sha, stopping)
            end = _Stop("ok", "OK", text, main)
    except Exception as e:
        end = _end(e)
    if stopping and stopping.is_set() and end.outcome in ("refused", "failed"):
        end = _Stop("skipped", "SERVER_STOPPED", SERVER_STOPPED)
    text = end.text
    if end.outcome != "off":
        try:
            db.begin_write(conn)
            audit.record(conn, project["id"], ACTION, "project", project["id"],
                         {"number": number, "commit": sha, "outcome": end.outcome, "code": end.code, "text": text,
                          **({"server_main": end.server_main} if end.server_main else {})},
                         actor_type="moshpit", actor_id="moshpit")
            conn.commit()
        except Exception as e:  # the push outcome stands; only the row is missing
            conn.rollback()
            log.warning("the audit row of a plan push is missing: %s", type(e).__name__)
            text = f"{text} The audit row could not be written ({type(e).__name__}).".strip()
    return {"ok": end.outcome in ("ok", "skipped", "off"), "outcome": end.outcome, "code": end.code, "text": text}
