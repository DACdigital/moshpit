"""Merge an approved task by its pull request on GitHub: one step, which the caller (`FlowService.github_pass`) repeats
while it says "wait". One step at a time per project.

The merge is claimed in the database (`forge_state` 'merging' and an audit row) before the merge call. A claim whose
answer was lost stays, and the next step asks GitHub first."""

import functools
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from moshpit import audit, db, stops
from moshpit.events import EventBus
from moshpit.flow import acceptance, checks, forge_flow, merge, merge_checks, merge_guard
from moshpit.flow.gitio import REPO_LOCK, branch_sha, git
from moshpit.gates import tasks
from moshpit.gates.errors import GateError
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


def merged_there(conn: sqlite3.Connection, project: dict, tid: str, *, runner: forge.Runner = forge.default_runner,
                 stopping: threading.Event | None = None) -> bool:
    """Is the task's pull request merged on GitHub? One read, no change. False when nobody can tell."""
    mode = forge_flow._wanted(conn, project)
    number = tasks.get(conn, project["id"], tid)["pr_number"]
    if mode is None or not mode.on or mode.config is None or not number:
        return False

    def ask() -> None:
        if (stopping is not None and stopping.is_set()) or stops.holds_posts(conn, project["id"], tid):
            raise forge.Stopped

    try:
        host = forge_merge.GitHubMerge(mode.config.owner_repo, mode.config.token(), forge.asked_first(runner, ask),
                                       mode.config.data_dir)
        return host.pull(int(number)).merged
    except (forge.Stopped, forge.ForgeError, forge_config.TokenFileError):
        return False


def _merge(run: _Run) -> Step:
    conn, project, pid, tid = run.conn, run.project, run.project["id"], run.tid
    task = tasks.get(conn, pid, tid)
    if task["status"] != "review":
        return Step("stop", "not_in_review")
    if not task["pr_number"]:
        return Step("wait", "no_pull_request")
    main, number = project["main_branch"], int(task["pr_number"])
    pull = run.host.pull(number)
    if pull.merged:  # no merge to guard any more, and main may have it: then the branch changes nothing against main
        return _take_over(run, task, pull)
    db.begin_write(conn)
    try:
        with REPO_LOCK:  # refuse before the slow work; the claim asks again, so nothing here is kept
            approval = merge.approved_gate(conn, pid, tid)
            if approval["payload"].get("scenario_changes"):
                raise GateError(409, "CHANGE_NOT_ON_GITHUB", f"task {tid} carries a wanted scenario change, and a merge "
                                "on GitHub cannot bring its new tests. Turn merging on GitHub off for this merge, or "
                                "withdraw the change")
            sha, _ = merge.approved_to_merge(conn, project, task, approval, auto_review=run.auto_review, **run.actor)
    finally:
        conn.rollback()

    took = run.take_main()
    if took is None or took["outcome"] not in ("taken", "same"):
        return Step("held", "stopped") if took and took["outcome"] == "held" else Step("wait", "main")
    with REPO_LOCK:
        main_sha = branch_sha(project["repo_path"], main)
        merge_guard.check(project["repo_path"], main_sha, sha, project["worktree_dir"], tid)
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
    if pull.merged:
        return Step("wait", "changed")  # the next step takes it over
    if pull.state != "open":
        return Step("stop", "closed")
    if pull.draft:
        return Step("wait", "draft")

    def still(task: dict) -> bool | None:
        """The local rules again, for what there is now: the reads took long. Whether to keep the branch, or None."""
        now = forge_flow._wanted(conn, project)
        if now is None or not now.on or now.config is None or now.config.owner_repo != run.host.repo:
            return None
        if said.why == "no_checks" and not now.config.no_checks:
            return None
        approval = merge.approved_gate(conn, pid, tid)
        got_sha, keep = merge.approved_to_merge(conn, project, task, approval, auto_review=run.auto_review, **run.actor)
        if got_sha != sha or branch_sha(project["repo_path"], main) != main_sha:
            return None
        merge_guard.check(project["repo_path"], main_sha, sha, project["worktree_dir"], tid)
        return keep

    claim = _claim(run, {"commit": sha, "pr": number, "was": task["forge_state"]}, still)
    if claim is None:
        return Step("wait", "changed")
    try:
        commit = run.host.merge(number, sha)
    except forge.Stopped:
        _release(run, claim, "stopped")  # the call was not sent
        raise
    except forge.ForgeError as e:
        if e.status in _REFUSED:
            _release(run, claim, "refused", forge.safe_reason(str(e), run.host.token))
            return Step("stop", "refused")
        return Step("wait", "no_answer")
    return _take_back(run, claim, commit)


def _on_merged[**P](part: Callable[P, Step]) -> Callable[P, Step]:
    """`part` runs when GitHub has the merge: a local rule that refuses there says so."""
    @functools.wraps(part)
    def marked(*args: P.args, **kwargs: P.kwargs) -> Step:
        try:
            return part(*args, **kwargs)
        except GateError as e:
            e.merged = True
            raise
    return marked


@_on_merged
def _take_over(run: _Run, task: dict, pull: forge_merge.Pull) -> Step:
    """A person merged the pull request. The gate and the review must cover what they merged."""
    conn, project, pid, tid = run.conn, run.project, run.project["id"], run.tid
    if pull.base != project["main_branch"]:
        return Step("stop", "merged_base")
    if merge.approved_gate(conn, pid, tid)["payload"].get("head") != pull.head:
        return Step("stop", "merged_head")

    def covered(task: dict) -> bool | None:
        merge.approved_gate(conn, pid, tid)  # still approved; its head was compared above
        merge.require_review(conn, pid, tid, auto_review=run.auto_review)
        return merge.keep_branches(conn, project, run.actor["actor_type"], run.actor["actor_id"])

    claim = _claim(run, {"commit": pull.head, "pr": int(task["pr_number"]), "was": task["forge_state"]}, covered)
    if claim is None:
        return Step("wait", "changed")
    return _take_back(run, claim, str(pull.merge_commit))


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
        return _take_back(run, claim, str(pull.merge_commit)) if pull.head == claim["commit"] else Step("stop", "merged_head")
    _release(run, claim, "not merged")
    return None if pull.state == "open" else Step("stop", "closed")


def _record(run: _Run, detail: dict) -> None:
    audit.record(run.conn, run.project["id"], ACTION, "task", run.tid, detail, actor_type="moshpit", actor_id="moshpit")


def _claim(run: _Run, claim: dict, rules: Callable[[dict], bool | None]) -> dict | None:
    """One write, under the locks a local merge holds: `rules` reads what allows the merge and says whether to keep the
    branch. None when it, or the task, says no; raises forge.Stopped when a stop holds, and GateError as `rules` does."""
    conn, pid = run.conn, run.project["id"]
    db.begin_write(conn)
    try:
        with REPO_LOCK:
            if stops.holds_posts(conn, pid, run.tid):
                raise forge.Stopped
            keep = rules(tasks.get(conn, pid, run.tid))
            if keep is None:
                return None
            changed = conn.execute("UPDATE task SET forge_state = 'merging' WHERE project_id = ? AND id = ?"
                                   " AND status = 'review' AND forge_state IS ?", (pid, run.tid, claim["was"])).rowcount
            if not changed:
                return None
            claim = {**claim, "keep": keep}
            _record(run, {"outcome": "claimed", **claim})
            conn.commit()
            return claim
    finally:
        if conn.in_transaction:
            conn.rollback()


def _release(run: _Run, claim: dict, why: str, words: str = "") -> None:
    """Give the claim back. `words`: what GitHub said, for the audit log only."""
    run.conn.execute("UPDATE task SET forge_state = ? WHERE project_id = ? AND id = ? AND forge_state = 'merging'",
                     (claim["was"], run.project["id"], run.tid))
    _record(run, {"outcome": why, "commit": claim["commit"], **({"words": words} if words else {})})
    run.conn.commit()


@_on_merged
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
