"""Push one task branch to the server, from the project's mirror, at the end of each run of the task.

The source is only ever the mirror, which agents cannot write. The project's own repo is read by `mirror_import`, and for
git-lfs: its config and its attributes files. The rules:
- it runs with `push.task_branches: true` in integrations.yaml, and in autonomous mode also with no value there, once
  the server is set; `push.branches` must allow the branch too (in autonomous mode no value there allows `task/*`);
- a project that uses git-lfs is not pushed;
- it sends the commit the run left on the task branch, noted when the run ended, as `refs/heads/task/<id>`: never what a
  later run added, never forced, never another branch;
- a person's stop holds it back: a stopped run, Kill the amps, a paused dispatcher, a held task;
- every commit the server's main does not have is scanned for credentials first. One finding refuses the push.

Lock order: the push lock, then per step the mirror's own locks. Only the push lock is held over the network; no
repo lock and no DB transaction is. The settings and the person's stops are read again right before the push, after
the last wait for a lock.

A push that Kill the amps held back is kept as a held step (`stops`), and made when the lead is started. So is a push
that a stop of the server ended; it is made at the next start. Both are made with every check, as if they were new.

Limits: a Kill pressed when the push already runs does not take it back; a branch deleted on the server between the
last look and the push is made again; after a push that failed moshpit asks the server if it has the commit, but a server
that takes it later, or a crash of moshpit, leaves a push that moshpit does not know of until the next one."""

import json
import logging
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from moshpit import audit, db, gitsafe, mirror, mirror_import, mirror_remote, push_scan, sandbox, stops
from moshpit.gates.errors import GateError
from moshpit.integrations import config
from moshpit.integrations.push import HOST_NOT_CONFIRMED, LFS_PROJECT, NEEDS_MIRROR, branch_allowed

log = logging.getLogger(__name__)

ACTION = "forge push"  # the audit action of every attempt
KILLED = "Not pushed: the project is stopped. Start the lead to push again."
HELD_STEP = "push_held"  # the held step of a push that Kill the amps held: a method of the flow service
TASK_STOPPED = "a person stopped this task. moshpit opens the pull request when a person starts it again."
SERVER_STOPPED = "Not pushed: moshpit was stopped during the push. It tries again when it starts."
QUIET = ("MOVED", "TASK_STATUS")  # a skip that says nothing about the work that waits
DONE = ("OK", "NO_NEW_COMMITS")  # the server has the commit
PUSHABLE = ("building", "review", "stuck")  # a done or cancelled task may have had its branch deleted on the server


class _Stop(Exception):
    """The push ends here. `text` is for the person: fixed words, never git's output, a URL or a host path."""

    def __init__(self, outcome: str, code: str, text: str, server_main: str | None = None):
        self.server_main = server_main  # for a push that found or left the commit on the server
        super().__init__(text)
        self.outcome, self.code, self.text = outcome, code, text


_KEYS = ("remote", "key", "branches", "task_branches")  # of the push section


class _Settings(NamedTuple):
    remote: str
    key: Path


def _check_keys(cfg: dict, pid: str) -> None:
    """Raises ConfigError for a key nobody reads: with the push on by default, a misspelled `task_branches: false` would
    not switch it off."""
    if unknown := sorted(str(k) for k in cfg if k not in _KEYS):
        raise config.ConfigError(f"{config.FILE}: {pid}.push has unknown keys: {', '.join(unknown)} (only "
                                 f"{', '.join(_KEYS)} are allowed)")


def _autonomous(conn: sqlite3.Connection, pid: str) -> bool:
    row = conn.execute("SELECT autonomy FROM project WHERE id = ?", (pid,)).fetchone()
    return row is not None and row["autonomy"] == "autonomous"


def _settings(conn: sqlite3.Connection, data_dir: Path | None, pid: str, branch: str, *,
              if_autonomous: bool = False, unset: str = "task/*") -> _Settings | None:
    """What integrations.yaml and the project's mode say about this push now; None when it is off. On by default with no
    server set is off too: `_missing` tells the person. `if_autonomous`: what they would say in autonomous mode; only for
    a text, no push asks that."""
    cfg = config.section(data_dir, pid, "push") or {}
    auto = if_autonomous or _autonomous(conn, pid)
    flag, entries = cfg.get("task_branches"), cfg.get("branches")
    if flag is None:
        flag = bool(auto and cfg.get("remote") and cfg.get("key"))
    if entries is None and auto:
        entries = [unset]  # what autonomous mode allows with no `push.branches`
    if flag is False:
        return None
    _check_keys(cfg, pid)
    if flag is not True:
        raise _Stop("refused", "PUSH_CONFIG", "push.task_branches must be true or false")
    if not cfg.get("remote") or not cfg.get("key"):
        raise _Stop("refused", "PUSH_CONFIG", "push config needs remote and key")
    if not branch_allowed(entries or [], branch):
        raise _Stop("skipped", "BRANCH_NOT_ALLOWED", "push.branches does not allow this branch")
    try:
        key = Path(str(cfg["key"])).expanduser()
    except (RuntimeError, ValueError):  # a user that does not exist, or a NUL byte after `~`
        raise _Stop("refused", "PUSH_CONFIG", gitsafe.KeyFileRefused.TEXT) from None
    return _Settings(str(cfg["remote"]), key)


def _task_may_leave(conn: sqlite3.Connection, pid: str, task_id: str, run_id: str) -> str | None:
    """Read fresh: the task is under work and no person stopped it. Returns the commit the task started from."""
    task = conn.execute("SELECT status, base_commit FROM task WHERE project_id = ? AND id = ?", (pid, task_id)).fetchone()
    run = conn.execute("SELECT status, exit_reason FROM run WHERE project_id = ? AND id = ?", (pid, run_id)).fetchone()
    if task is None or run is None:
        raise _Stop("refused", "UNKNOWN_RUN", "the project has no such task or run")
    if task["status"] not in PUSHABLE:
        raise _Stop("skipped", "TASK_STATUS", f"the task is {task['status']}")
    if run["status"] == "running":  # its end could not be stored, so nobody can tell if a person stopped it
        raise _Stop("skipped", "RUN_NOT_ENDED", "Not pushed: the end of the last run is not recorded")
    if stops.killed(conn, pid):  # first: Kill the amps also stops the runs, and the person must know which stop it is
        raise _Stop("skipped", "STOPPED", KILLED)
    paused = conn.execute("SELECT 1 FROM dispatch_state WHERE project_id = ? AND paused_at IS NOT NULL", (pid,)).fetchone()
    held = conn.execute("SELECT 1 FROM dispatch_hold WHERE project_id = ? AND task_id = ?", (pid, task_id)).fetchone()
    for stopped, text in ((run["exit_reason"] == "stopped", "Not pushed: the last run was stopped"),
                          (paused, "Not pushed: a person paused the project"),
                          (held, "Not pushed: a person holds this task")):
        if stopped:
            raise _Stop("skipped", "STOPPED", f"{text}. The commits go with the next push of this task.")
    return task["base_commit"]


# What a refusal of the mirror or its network side means for the push. Any other category: MIRROR_UNAVAILABLE.
_MIRROR = {
    "not_fast_forward": ("refused", "NOT_FAST_FORWARD", (
        "the task branch was rewritten: it does not contain the commit moshpit holds for the push, and that one is "
        "not replaced")),
    "missing": ("refused", "NEEDS_MIRROR", NEEDS_MIRROR),
    "no_main": ("refused", "MIRROR_MAIN_UNCONFIRMED", "a person must confirm the main branch of the mirror first"),
    "main_pending": ("refused", "MIRROR_MAIN_UNCONFIRMED", "a person must confirm the main branch of the mirror first"),
    "moved": ("skipped", "MOVED", "the task branch has a newer commit, which has its own push"),
    "no_server_main": ("refused", "SERVER_MAIN_UNREADABLE", mirror.MESSAGES["no_server_main"]),
    "host_key": ("refused", "HOST_NOT_CONFIRMED", HOST_NOT_CONFIRMED),
    "bad_remote": ("refused", "PUSH_CONFIG", mirror.MESSAGES["bad_remote"]),
    "bad_key": ("refused", "PUSH_CONFIG", mirror.MESSAGES["bad_key"]),
    "bad_path": ("refused", "PUSH_CONFIG", mirror.MESSAGES["bad_path"]),
}


def _mirror_stop(e: mirror.MirrorUnavailable) -> _Stop:
    if isinstance(e, mirror_remote.RemoteFailed):
        return _Stop("failed", "REMOTE_FAILED", _failed("the call to the server failed", e))
    return _Stop(*_MIRROR.get(e.category, ("refused", "MIRROR_UNAVAILABLE", e.message)))


def _failed(what: str, e: mirror_remote.RemoteFailed) -> str:
    return f"{what} ({'time limit' if e.exit_code is None else f'exit {e.exit_code}, id {e.output_hash}'})"


def _scan(m: Path, base: str | None, sha: str) -> None:
    """Every commit the push would send. `base` is a commit of the server's main, or None: then the whole history."""
    try:
        hit = push_scan.find_credential(m, base, sha)
    except push_scan.ScanFailed as e:
        if base is None and e.reason in (push_scan.ScanFailed.TOO_LARGE, push_scan.ScanFailed.TOO_LONG):
            raise _Stop("refused", "HISTORY_TOO_LARGE", (
                "moshpit knows no commit of the server's main branch, so it must check the whole history for "
                "credentials, and the history is over the limit of that check")) from None
        raise _Stop("refused", "SCAN_FAILED", e.reason) from None
    if hit:
        raise _Stop("refused", "CREDENTIAL", (
            f"commit {hit.commit[:12]} has a credential ({hit.pattern}). A later commit that removes it does not help: "
            "the push would send this one too"))


def _also_sent(server: mirror_remote.ServerMain, ahead: int | None) -> str:
    """What the branch carries besides the task's own work, for the person."""
    if ahead is None:
        return "It may also contain commits from main that are not on the server yet."
    if not ahead:
        return ""
    count = f"{'' if server.base == server.sha else 'up to '}{ahead} commit{'' if ahead == 1 else 's'}"
    return f"It also contains {count} from main that {'is' if ahead == 1 else 'are'} not on the server yet."


def _server_has(at: tuple[Path, str, str], net: dict, ref: str, sha: str) -> bool:
    """After a push that failed: the server took the commit all the same, for example before the time limit."""
    try:
        return mirror_remote.ls_remote(*at, **net).get(ref) == sha
    except mirror.MirrorUnavailable:
        return False


def _push(conn: sqlite3.Connection, project: dict, task_id: str, run_id: str, sha: str, data_dir: Path | None,
          stopping: threading.Event | None = None) -> tuple[str, str]:
    """The text of a push that worked, and the server's main. Everything else is a `_Stop` or a MirrorUnavailable."""
    pid, branch = project["id"], f"task/{task_id}"
    settings = _settings(conn, data_dir, pid, branch)
    if settings is None or data_dir is None:
        raise _Stop("off", "OFF", "")
    at, ref = (data_dir, pid, project["main_branch"]), f"refs/heads/{branch}"
    net = settings._asdict()
    _task_may_leave(conn, pid, task_id, run_id)  # before the waits: work that a person stopped is not even imported
    if stopping and stopping.is_set():
        raise _Stop("skipped", "SERVER_STOPPED", SERVER_STOPPED)
    if gitsafe.uses_lfs(project["repo_path"], project["main_branch"], sha):  # the mirror has only pointers
        raise _Stop("refused", "LFS_PROJECT", f"Not pushed: {LFS_PROJECT}.")
    mirror_import.import_task(data_dir, pid, task_id, project["main_branch"], repo_path=project["repo_path"], sha=sha)
    with mirror.push_lock(data_dir, pid):
        start = _task_may_leave(conn, pid, task_id, run_id)
        m = mirror_remote.check_ready(*at, ref=ref, sha=sha)
        try:
            server = mirror_remote.server_main(*at, **net)
        except mirror_remote.RemoteFailed as e:
            text = _failed("the server's main branch could not be read", e)
            raise _Stop("refused", "SERVER_MAIN_UNREADABLE", text) from None
        _scan(m, server.base, sha)
        ahead = mirror_remote.count_ahead(*at, base=server.base, start=start, sha=sha)
        there = mirror_remote.ls_remote(*at, **net).get(ref)
        if there == sha:
            mirror_remote.set_pushed(*at, remote=settings.remote, ref=ref, sha=sha)
            raise _Stop("skipped", "NO_NEW_COMMITS", "the server already has this commit", server.sha)
        if there is None and mirror_remote.pushed_sha(*at, remote=settings.remote, ref=ref):
            raise _Stop("refused", "BRANCH_DELETED", (
                f"the branch {branch} was deleted on the server, so moshpit does not push it again. Its commits are "
                "still in the project"))
        if there and not mirror_remote.contains(*at, sha=sha, older=there):
            raise _Stop("refused", "NOT_FAST_FORWARD", (
                "the branch on the server has a commit that is not in this one; moshpit never forces a push"))

        def last_check() -> None:
            if stopping and stopping.is_set():
                raise _Stop("skipped", "SERVER_STOPPED", SERVER_STOPPED)
            if _settings(conn, data_dir, pid, branch) != settings:
                raise _Stop("skipped", "SETTINGS_CHANGED", "the push settings changed while this push waited")
            _task_may_leave(conn, pid, task_id, run_id)
        try:
            mirror_remote.push_ref(*at, **net, ref=ref, sha=sha, last_check=last_check)
        except mirror_remote.RemoteFailed:
            if not _server_has(at, net, ref, sha):
                raise
        text = _also_sent(server, ahead)
        try:
            mirror_remote.set_pushed(*at, remote=settings.remote, ref=ref, sha=sha)
        except mirror.MirrorUnavailable as e:  # the push itself worked
            text = f"{text} moshpit could not note this push: {mirror.MESSAGES[e.category]}.".strip()
    return text, server.sha


def _told_before(conn: sqlite3.Connection, pid: str, task_id: str, code: str, text: str) -> bool:
    if text == KILLED:  # told once, and again after any other outcome
        last = conn.execute("SELECT json_extract(detail, '$.text') FROM audit_event WHERE project_id = ? AND action = ?"
                            " AND object_id = ? ORDER BY id DESC LIMIT 1", (pid, ACTION, task_id)).fetchone()
        return last is not None and last[0] == text
    row = conn.execute("SELECT 1 FROM audit_event WHERE project_id = ? AND action = ? AND object_id = ?"
                       " AND json_extract(detail, '$.code') = ? AND json_extract(detail, '$.text') = ? LIMIT 1",
                       (pid, ACTION, task_id, code, text)).fetchone()
    return row is not None


def _keep(conn: sqlite3.Connection, pid: str, task_id: str, run_id: str, sha: str) -> None:
    """Which run and commit wait: the newest of each task. No commit here."""
    conn.execute("DELETE FROM held_step WHERE project_id = ? AND step = ? AND json_extract(args, '$[1]') = ?",
                 (pid, HELD_STEP, task_id))
    stops.keep(conn, pid, HELD_STEP, [pid, task_id, run_id, sha])


def _tell(conn: sqlite3.Connection, pid: str, task_id: str, run_id: str, sha: str | None, end: _Stop) -> dict:
    """The result of a push for the caller, with its audit row. A push that waits is stored in the same transaction, so
    that the person always sees why."""
    outcome, code, text, first = end.outcome, end.code, end.text, True
    if outcome != "off":
        try:
            db.begin_write(conn)
            if sha and text in (KILLED, SERVER_STOPPED):
                _keep(conn, pid, task_id, run_id, sha)
            first = not _told_before(conn, pid, task_id, code, text)
            if first or text != KILLED:
                audit.record(conn, pid, ACTION, "task", task_id,
                             {"task": task_id, "run": run_id, "commit": sha, "outcome": outcome, "code": code, "text": text,
                              **({"server_main": end.server_main} if end.server_main else {})},
                             actor_type="moshpit", actor_id="moshpit")
            conn.commit()
        except Exception as e:  # the push outcome stands; only the row is missing
            conn.rollback()
            log.warning("the audit row of a task push is missing: %s", type(e).__name__)
            text = f"{text} The audit row could not be written ({type(e).__name__}).".strip()
    return {"ok": outcome in ("ok", "skipped", "off"), "outcome": outcome, "code": code, "text": text, "first": first}


def _end(e: Exception) -> _Stop:
    """What an error of a push means for the person."""
    if isinstance(e, _Stop):
        return e
    if isinstance(e, mirror.MirrorUnavailable):
        return _mirror_stop(e)
    if isinstance(e, config.ConfigError):
        return _Stop("failed", "PUSH_CONFIG", str(e))
    log.warning("task push failed: %s", type(e).__name__)  # the type only: the text may name a host path or the remote
    return _Stop("failed", "FAILED", f"the push failed ({type(e).__name__})")


def _refusal(check: Callable[[], object]) -> str:
    """The category of a refusal of the mirror side, or "" when `check` passes."""
    try:
        check()
    except mirror.MirrorUnavailable as e:
        return e.category
    return ""


def _has_git_remote(conn: sqlite3.Connection, pid: str) -> bool:
    """True also when the project's repo cannot be read: the setup is then named, not hidden."""
    repo = conn.execute("SELECT repo_path FROM project WHERE id = ?", (pid,)).fetchone()["repo_path"]
    try:
        r = gitsafe.run(repo, "remote")
    except (OSError, ValueError, GateError):
        return True
    return r.returncode != 0 or bool(r.stdout.strip())


def _missing(conn: sqlite3.Connection, data_dir: Path, pid: str) -> list[str]:
    """What an autonomous project still needs before a task branch can be pushed. Empty in another mode, and when the
    person switched the push off. Raises ConfigError. No network call and no wait for a lock: the project
    page asks this at each load."""
    if not _autonomous(conn, pid):
        return []
    cfg = config.section(data_dir, pid, "push") or {}
    if cfg.get("task_branches") is False:
        return []
    _check_keys(cfg, pid)
    if cfg.get("task_branches") is None and not cfg.get("remote") and not _has_git_remote(conn, pid):
        return []  # work that stays on this computer: there is nothing to push to, and nobody asked for it
    out, remote = [], str(cfg.get("remote") or "")
    no_remote = _refusal(lambda: mirror_remote.remote_host(remote))
    if no_remote:
        out.append(f"push.remote in {config.FILE}, the ssh address of the server")
    try:
        gitsafe.check_key_file(Path(str(cfg.get("key") or "")).expanduser())
    except (gitsafe.KeyFileRefused, RuntimeError, ValueError):  # as in `_settings`
        out.append(f"push.key in {config.FILE}, the path of a private deploy key file with mode 0600")
    if _refusal(lambda: mirror_remote.check_host_key(data_dir, pid, None if no_remote else remote)):
        out.append(f"the host key of the server, confirmed by you: run `moshpit mirror trust-host {pid}`")
    main = conn.execute("SELECT main_branch FROM project WHERE id = ?", (pid,)).fetchone()["main_branch"]
    state = _refusal(lambda: mirror_remote.check_main(data_dir, pid, main))
    if state == "missing":
        out.append(f"the push mirror: run `moshpit mirror setup {pid}`")
    elif state == "no_main":
        out.append(f"a main branch in the push mirror, confirmed by you: run `moshpit mirror setup {pid}`")
    elif state:
        out.append(f"a push mirror that can be used ({mirror.MESSAGES[state]})")
    return out


def is_on(conn: sqlite3.Connection, pid: str, *, if_autonomous: bool = False) -> bool:
    """The project is in autonomous mode and its settings let task branches out. `if_autonomous`: as in `_settings`."""
    try:
        return (if_autonomous or _autonomous(conn, pid)) and _settings(
            conn, config.data_dir_of(conn), pid, "task/any", if_autonomous=if_autonomous) is not None
    except (_Stop, config.ConfigError):
        return False


def why_not(conn: sqlite3.Connection, pid: str, task_id: str, run_id: str, sha: str,
            stopping: threading.Event | None) -> str:
    """Why the next step after the push of `sha` may not run now, or "". Kill the amps, a stop of the task and a stop of the
    server store the push again, so that the step is tried when they are over."""
    try:
        if stopping and stopping.is_set():
            raise _Stop("skipped", "SERVER_STOPPED", SERVER_STOPPED)
        _task_may_leave(conn, pid, task_id, run_id)
        if stops.holds_posts(conn, pid, task_id):  # Kill and a pause are refused above: a person stopped this task
            raise _Stop("skipped", "STOPPED", TASK_STOPPED)
    except _Stop as e:
        if e.text in (KILLED, SERVER_STOPPED, TASK_STOPPED):
            with conn:
                _keep(conn, pid, task_id, run_id, sha)
        return e.text.removeprefix("Not pushed: ")
    return "" if is_on(conn, pid) else "the push of task branches was switched off. The next push of this task tries again."


def adds_nothing(conn: sqlite3.Connection, project: dict, task: dict, sha: str, stopping: threading.Event | None) -> bool:
    """The pushed `sha` has no commit of the task itself. False when that cannot be told."""
    pid, data_dir = project["id"], config.data_dir_of(conn)
    try:
        settings = _settings(conn, data_dir, pid, f"task/{task['id']}")
        if settings is None or data_dir is None:
            return False
        with sandbox.stoppable(stopping or threading.Event()):
            return mirror_remote.adds_nothing(data_dir, pid, project["main_branch"], remote=settings.remote,
                                              start=task["base_commit"], sha=sha)
    except (_Stop, config.ConfigError, mirror.MirrorUnavailable):
        return False


def server_main(conn: sqlite3.Connection, pid: str, task_id: str, sha: str) -> str | None:
    """The server's main at the last push of the task, when that push brought `sha` there. None when it is not known."""
    row = conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND action = ? AND object_id = ?"
                       " ORDER BY id DESC LIMIT 1", (pid, ACTION, task_id)).fetchone()
    last = json.loads(row["detail"]) if row else {}
    return last.get("server_main") if last.get("commit") == sha else None


def not_pushed(conn: sqlite3.Connection, pid: str) -> list[dict]:
    """The tasks under work whose last push did not happen, with the reason for the person. None while it is off. In
    autonomous mode, while the push is not set up: one entry with no task, which says what is missing."""
    try:
        data_dir = config.data_dir_of(conn)
        try:
            missing = _missing(conn, data_dir, pid) if data_dir else []
            why = f"Missing: {'; '.join(missing)}" if missing else ""
        except config.ConfigError as e:
            why = _end(e).text
        if why:
            text = f"{why}. To work without it, set push.task_branches to false in {config.FILE}."
            return [{"id": "", "title": "Task branches are not pushed yet", "text": text}]
        if data_dir is None or _settings(conn, data_dir, pid, "task/any") is None:
            return []
    except (_Stop, config.ConfigError):
        pass  # wanted, but the settings are wrong: that is a reason too
    return [{"id": r["id"], "title": r["title"], "text": r["text"]} for r in _last_pushes(conn, pid)
            if r["code"] not in DONE]


def last_push_failed(conn: sqlite3.Connection, pid: str, task_id: str) -> bool:
    """Whether this task's last push did not land, whatever the push setup is: it reads the task's own audit rows."""
    return any(r["id"] == task_id and r["code"] not in DONE for r in _last_pushes(conn, pid))


def _last_pushes(conn: sqlite3.Connection, pid: str) -> list[sqlite3.Row]:
    """The last push of each task under work: id, title, code, text, sha."""
    marks, quiet = ",".join("?" * len(PUSHABLE)), ",".join("?" * len(QUIET))
    return conn.execute(
        "SELECT t.id, t.title, json_extract(a.detail, '$.code') AS code, json_extract(a.detail, '$.text') AS text,"
        " json_extract(a.detail, '$.commit') AS sha FROM (SELECT object_id, MAX(id) AS id FROM audit_event WHERE project_id = ? AND action = ?"
        f" AND json_extract(detail, '$.code') NOT IN ({quiet}) GROUP BY object_id) last"
        " JOIN audit_event a ON a.id = last.id JOIN task t ON t.project_id = ? AND t.id = last.object_id"
        f" WHERE t.status IN ({marks}) ORDER BY t.rowid", (pid, ACTION, *QUIET, pid, *PUSHABLE)).fetchall()


def pushed(conn: sqlite3.Connection, pid: str) -> list[tuple[str, str]]:
    """The tasks under work whose last push left their commit on the server, with that commit."""
    return [(r["id"], r["sha"]) for r in _last_pushes(conn, pid) if r["code"] in DONE]


def waits_for_task(conn: sqlite3.Connection, pid: str, task_id: str, sha: str) -> bool:
    """A person stopped the task, and the server has `sha`: the next step waits, and there is nothing to push."""
    return stops.work_stopped_at(conn, pid, task_id) is not None and (task_id, sha) in pushed(conn, pid)


def run_commit(conn: sqlite3.Connection, project: dict, task_id: str, *, run_id: str,
               is_last: Callable[[], bool]) -> str | None:
    """The commit that run `run_id`, which just ended, leaves on the task branch: the only one its push may send. None
    when there is nothing to push: it is off, a later run of the task started (it has its own push), or the branch
    cannot be read (told like a push that did not happen). `is_last` is asked after the read: a later run is known
    before it can commit, so a commit read while `is_last` holds is not from one."""
    pid = project["id"]
    try:
        data_dir = config.data_dir_of(conn)
        if data_dir is None or _settings(conn, data_dir, pid, f"task/{task_id}") is None:
            return None
        sha = mirror_import.task_head(data_dir, task_id, repo_path=project["repo_path"])
        return sha if is_last() else None
    except Exception as e:
        _tell(conn, pid, task_id, run_id, None, _end(e))
        return None


def not_taken_over(conn: sqlite3.Connection, project: dict, task_id: str, *, run_id: str, code: str, text: str,
                   is_last: Callable[[], bool]) -> None:
    """The run `run_id` ended and its commits could not be taken over into the project repo: told as a push that did not
    happen, when the push is on and no later run of the task started."""
    pid = project["id"]
    try:
        data_dir = config.data_dir_of(conn)
        if data_dir is None or _settings(conn, data_dir, pid, f"task/{task_id}") is None or not is_last():
            return
        end = _Stop("refused", code, text)
    except Exception as e:
        end = _end(e)
    _tell(conn, pid, task_id, run_id, None, end)


def push_task_branch(conn: sqlite3.Connection, project: dict, task_id: str, *, run_id: str, sha: str,
                     stopping: threading.Event | None = None) -> dict:
    """Push the commit `sha`, which run `run_id` left (`run_commit`), as the branch of the task. It is imported first
    when the mirror does not have it. Never raises. Once `stopping` is set, a git call or a wait for a lock ends and
    nothing new is sent.

    Returns {ok, outcome, code, text, first}. `outcome` is ok, skipped, refused, failed or off. `text` is for the person.
    `first` is False when an earlier push of this task ended with the same `code` and `text`: a caller shows
    such a text once. Every outcome but off writes one audit row; while Kill the amps holds, only the first does.
    The caller holds no repo lock and no DB transaction: with a transaction open, nothing is pushed."""
    if conn.in_transaction:  # the audit write needs the lock; a rollback would drop the caller's work
        return {"ok": False, "outcome": "failed", "code": "IN_TRANSACTION", "first": True,
                "text": "a database transaction is open; nothing was pushed"}
    try:
        with sandbox.stoppable(stopping or threading.Event()):
            text, main = _push(conn, project, task_id, run_id, sha, config.data_dir_of(conn), stopping)
            end = _Stop("ok", "OK", text, main)
    except Exception as e:
        end = _end(e)
    if stopping and stopping.is_set() and end.outcome in ("refused", "failed"):
        end = _Stop("skipped", "SERVER_STOPPED", SERVER_STOPPED)
    return _tell(conn, project["id"], task_id, run_id, sha, end)
