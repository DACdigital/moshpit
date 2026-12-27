"""Merge an approved task by its pull request on GitHub: one step, which the caller repeats while it says "wait". One step
at a time per project. Nothing calls it yet.

The merge is claimed in the database (`forge_state` 'merging' and an audit row) before the merge call. A claim whose
answer was lost stays, and the next step asks GitHub first."""

import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from moshpit import audit, db, stops
from moshpit.events import EventBus
from moshpit.flow import acceptance, checks, forge_flow, merge, merge_checks
from moshpit.flow.gitio import REPO_LOCK, branch_sha, git
from moshpit.gates import tasks
from moshpit.integrations import config, forge, forge_config, forge_merge

ACTION = "github merge"
_REFUSED = (405, 409, 422)  # only these say for sure that nothing was merged


@dataclass(frozen=True)
class Step:
    outcome: str  # "done", "wait" (call again later), "stop" (a person decides) or "held" (a stop)
    why: str
    names: tuple[str, ...] = ()  # the checks that are the reason; GitHub's words


class Memory:
    """What the steps of a project remember between calls. Not stored: after a restart the quiet time starts again."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._quiet: dict[str, tuple[tuple, float]] = {}
        self.checked: dict[str, tuple[str, str]] = {}  # task -> (commit, main) whose merge check passed

    def unchanged_for(self, tid: str, snapshot: tuple) -> float:
        seen, since = self._quiet.get(tid, (None, 0.0))
        if seen != snapshot:
            since = self._clock()
            self._quiet[tid] = (snapshot, since)
        return self._clock() - since

    def forget(self, tid: str) -> None:
        self._quiet.pop(tid, None)


@dataclass
class _Run:
    conn: sqlite3.Connection
    bus: EventBus
    project: dict
    tid: str
    host: forge_merge.GitHubMerge
    memory: Memory
    take_main: Callable[[], dict | None]
    actor: dict[str, str]
    auto_review: bool
    timeout: int
    ask: Callable[[], None]  # raises forge.Stopped while a stop holds


def step(conn: sqlite3.Connection, project: dict, tid: str, *, bus: EventBus, memory: Memory, take_main: Callable[[], dict | None],
         actor_type: str, actor_id: str, auto_review: bool, runner: forge.Runner = forge.default_runner,
         stopping: threading.Event | None = None, timeout: int = checks.TIMEOUT_S) -> Step:
    """`take_main`: `github_main.take` for this project. Raises GateError when a local rule refuses the merge, as a
    local merge does. Call it with no transaction open: it waits for the network."""
    mode = forge_flow._wanted(conn, project)
    if mode is None or not mode.on or mode.config is None:
        return Step("wait", "off")
    pid = project["id"]

    def ask() -> None:
        if (stopping is not None and stopping.is_set()) or stops.holds_posts(conn, pid, tid):
            raise forge.Stopped

    try:
        host = forge_merge.GitHubMerge(mode.config.owner_repo, mode.config.token(), forge.asked_first(runner, ask),
                                       mode.config.data_dir)
        run = _Run(conn, bus, project, tid, host, memory, take_main,
                   {"actor_type": actor_type, "actor_id": actor_id}, auto_review, timeout, ask)
        task = tasks.get(conn, pid, tid)
        if task["forge_state"] == "merging" and (out := _ask_first(run, task)):
            return out
        return _merge(run)
    except forge.Stopped:
        return Step("held", "stopped")
    except (forge.ForgeError, forge_config.TokenFileError):
        return Step("wait", "github")


def _merge(run: _Run) -> Step:
    conn, project, pid, tid = run.conn, run.project, run.project["id"], run.tid
    task = tasks.get(conn, pid, tid)
    if task["status"] != "review":
        return Step("stop", "not_in_review")
    if not task["pr_number"]:
        return Step("wait", "no_pull_request")
    main = project["main_branch"]
    db.begin_write(conn)
    try:
        with REPO_LOCK:
            approval = merge.approved_gate(conn, pid, tid)
            sha, keep = merge.approved_to_merge(conn, project, task, approval, auto_review=run.auto_review, **run.actor)
        conn.commit()
    finally:
        if conn.in_transaction:
            conn.rollback()

    took = run.take_main()
    if took is None or took["outcome"] not in ("taken", "same"):
        return Step("held", "stopped") if took and took["outcome"] == "held" else Step("wait", "main")
    main_sha = branch_sha(project["repo_path"], main)
    if run.memory.checked.get(tid) != (sha, main_sha):  # not again while GitHub's checks run
        spec = acceptance.should_run(conn, project, task)
        commands = checks.merge_commands(conn, project, task, spec)
        conn.commit()
        merged = checks.merged_with_main(project, task, **commands, timeout=run.timeout, main_sha=main_sha, head_sha=sha,
                                         data_dir=config.data_dir_of(conn))
        if not merged["ok"]:
            return Step("stop", "merge_check", (merged["reason"],))
        run.memory.checked[tid] = (sha, main_sha)

    # Everything below is read now, right before the claim: no stored answer decides.
    number = int(task["pr_number"])
    ours = {r["github_review_id"] for r in conn.execute(
        "SELECT p.github_review_id FROM review_post p JOIN review r ON r.uid = p.review_uid WHERE p.project_id = ?"
        " AND p.task_id = ? AND p.pr = ? AND r.verdict = 'approve' AND p.github_review_id IS NOT NULL",
        (pid, tid, number))}
    if not any(r.id in ours and r.commit == sha and r.state != "DISMISSED" for r in run.host.reviews(number)):
        return Step("wait", "review")  # by the id moshpit stored: anybody can copy the text of a review
    try:
        got = run.host.checks(sha)
    except forge.ForgeError:
        run.memory.forget(tid)
        return Step("wait", "unreadable")
    unchanged = run.memory.unchanged_for(tid, merge_checks.snapshot(sha, got))
    mode = forge_flow._wanted(conn, project)
    said = merge_checks.decide(got, no_checks=bool(mode and mode.config and mode.config.no_checks),
                               unchanged_for=unchanged)
    if said.verdict != "go":
        return Step(said.verdict, said.why, said.names)
    if run.host.branch_head(main) != took["commit"]:
        return Step("wait", "main")
    pull = run.host.pull(number)
    if pull.head != sha:
        return Step("stop", "head_moved")
    if pull.base != main:
        return Step("stop", "base")
    if not pull.merged and pull.state != "open":
        return Step("stop", "closed")
    if not pull.merged and pull.draft:
        return Step("wait", "draft")

    claim = {"commit": sha, "pr": number, "keep": keep, "was": task["forge_state"]}
    if not _claim(run, claim):
        return Step("wait", "changed")
    if pull.merged:  # by a person, with the commit that was approved
        return _take_back(run, claim, str(pull.merge_commit))
    try:
        commit = run.host.merge(number, sha)
    except forge.Stopped:
        _release(run, claim, "stopped")  # the call was not sent
        raise
    except forge.ForgeError as e:
        if e.status in _REFUSED:
            _release(run, claim, "refused", str(e))
            return Step("stop", "refused")
        return Step("wait", "no_answer")
    return _take_back(run, claim, commit)


def _ask_first(run: _Run, task: dict) -> Step | None:
    """A claim is there: what did GitHub do? None: nothing, the claim is given back and the step starts again."""
    row = run.conn.execute("SELECT json_extract(detail, '$.commit') AS commit_id, json_extract(detail, '$.pr') AS pr,"
                           " json_extract(detail, '$.keep') AS keep, json_extract(detail, '$.was') AS was"
                           " FROM audit_event WHERE project_id = ? AND object_id = ? AND action = ?"
                           " AND json_extract(detail, '$.outcome') = 'claimed' ORDER BY id DESC LIMIT 1",
                           (run.project["id"], run.tid, ACTION)).fetchone()
    claim = {"commit": row["commit_id"], "pr": row["pr"], "keep": bool(row["keep"]), "was": row["was"]}
    pull = run.host.pull(claim["pr"])
    if pull.merged:
        return _take_back(run, claim, str(pull.merge_commit)) if pull.head == claim["commit"] else Step("stop", "head_moved")
    _release(run, claim, "not merged")
    return None if pull.state == "open" else Step("stop", "closed")


def _record(run: _Run, detail: dict) -> None:
    audit.record(run.conn, run.project["id"], ACTION, "task", run.tid, detail, actor_type="moshpit", actor_id="moshpit")


def _claim(run: _Run, claim: dict) -> bool:
    """One write. False when the task changed since it was read; raises forge.Stopped when a stop holds."""
    conn, pid = run.conn, run.project["id"]
    db.begin_write(conn)
    try:
        if stops.holds_posts(conn, pid, run.tid):
            raise forge.Stopped
        changed = conn.execute("UPDATE task SET forge_state = 'merging' WHERE project_id = ? AND id = ?"
                               " AND status = 'review' AND forge_state IS ?", (pid, run.tid, claim["was"])).rowcount
        if not changed:
            return False
        _record(run, {"outcome": "claimed", **claim})
        conn.commit()
        return True
    finally:
        if conn.in_transaction:
            conn.rollback()


def _release(run: _Run, claim: dict, why: str, words: str = "") -> None:
    """Give the claim back. `words`: what GitHub said, for the audit log only."""
    run.conn.execute("UPDATE task SET forge_state = ? WHERE project_id = ? AND id = ? AND forge_state = 'merging'",
                     (claim["was"], run.project["id"], run.tid))
    _record(run, {"outcome": why, "commit": claim["commit"], **({"words": words[:300]} if words else {})})
    run.conn.commit()


def _take_back(run: _Run, claim: dict, merge_commit: str) -> Step:
    """GitHub has the merge. The task is done once the project's main has it too."""
    conn, project, pid, tid = run.conn, run.project, run.project["id"], run.tid
    run.ask()  # the merge call is out: a stop now leaves the claim, and a later step finishes
    took = run.take_main()
    if took and took["outcome"] == "held":
        return Step("held", "stopped")
    db.begin_write(conn)
    try:
        with REPO_LOCK:
            repo = project["repo_path"]
            main = branch_sha(repo, project["main_branch"])
            if git(repo, "merge-base", "--is-ancestor", merge_commit, main, check=False).returncode != 0:
                return Step("wait", "take_back")
            task = tasks.get(conn, pid, tid)
            if task["status"] != "review":
                return Step("stop", "not_in_review")
            if branch_sha(repo, task["branch"]) != claim["commit"]:
                return Step("stop", "newer_work")  # the worktree goes by force: it must hold nothing newer
            conn.execute("UPDATE task SET forge_state = 'merged' WHERE project_id = ? AND id = ?", (pid, tid))
            _record(run, {"outcome": "merged", "commit": claim["commit"], "merge_commit": merge_commit,
                          "pr": claim["pr"]})
            done = merge.finish_merged(conn, project, task, merge_commit, keep=claim["keep"], **run.actor)
    finally:
        if conn.in_transaction:
            conn.rollback()
    branches = merge.clean_up_merged(conn, run.bus, project, task, done, **run.actor)
    if branches["local"] == "deleted":
        merge.delete_remote(conn, project, task, branches, **run.actor)
    conn.commit()
    return Step("done", "merged")
