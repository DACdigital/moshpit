"""Merge a reviewed task branch into main, then a guarded push if configured. Conflicts park the task as stuck."""

import json
import os
import re
import sqlite3
from pathlib import Path
from typing import NoReturn

import yaml

from moshpit import audit, db, push_scan, sync
from moshpit.flow import acceptance, checks, forge_flow, hygiene, known_red, merge_guard, po, reviewed, scenario_change, team_findings
from moshpit.flow.discovery import publish
from moshpit.flow.gitio import REPO_LOCK, branch_sha, git, git_bytes, head
from moshpit.gates import approvals, tasks
from moshpit.privacy import scrub_paths, short_reason
from moshpit.gates.errors import GateError
from moshpit.integrations import push
from moshpit.worktree import WorktreeError, WorktreeManager
from moshpit.safe_read import read_text_safe


class MergeConflict(GateError):
    def __init__(self, task_id: str, files: list[str]):
        super().__init__(409, "MERGE_CONFLICT", f"task {task_id} conflicts with main in {len(files)} file(s); it is now stuck")
        self.files = files


def keep_branches(conn, project: dict, actor_type: str, actor_id: str) -> bool:
    """True when the project turned off branch deletion AND names a live decision that allows it. Otherwise the
    setting is ignored and a warning goes to the audit log."""
    try:
        data = yaml.safe_load(read_text_safe(Path(project["repo_path"]) / ".moshpit" / "project.yaml")) or {}
        cfg = data.get("branches") or {}
        if not isinstance(cfg, dict) or cfg.get("delete_merged") is not False:
            return False
        did = str(cfg.get("decision") or "")
    except (OSError, ValueError, yaml.YAMLError, AttributeError):
        return False
    # the decision must be live and about branches, not any decision id (review of #17)
    live = po.live_decision(project["repo_path"], did, r"\bbranch")
    if live:
        return True
    audit.record(conn, project["id"], "branch opt-out ignored", "project", project["id"],
                 {"decision": did or None, "reason": "branches.delete_merged=false needs a live decision id in `decision`"},
                 actor_type=actor_type, actor_id=actor_id)
    return False


def _delete_branches(conn, bus, project, task, *, keep: bool, actor_type, actor_id) -> dict:
    """Delete the merged task branch locally (`git branch -d` only, never -D), then on the remote if main was pushed."""
    repo, branch, pid = project["repo_path"], task["branch"], project["id"]
    if keep:
        return {"local": "kept", "remote": "kept"}
    if not str(branch or "").startswith("task/"):
        return {"local": "skipped"}
    r = git(repo, "branch", "-d", branch, check=False)
    local = "deleted" if r.returncode == 0 else "failed"
    audit.record(conn, pid, "branch deleted" if local == "deleted" else "branch delete failed", "branch", branch,
                 {"output": short_reason(r.stderr or r.stdout)} if local == "failed" else {},
                 actor_type=actor_type, actor_id=actor_id)
    return {"local": local}


def merge_task(conn: sqlite3.Connection, bus, project: dict, task: dict, *, actor_type: str, actor_id: str,
               auto_review: bool = True, merge_on_github: bool = False) -> dict:
    """`git merge --no-ff task/<id>` in the project repo, mark the task done, remove its worktree. `auto_review`: moshpit
    reviews every task, so one without a review is not merged. `merge_on_github`: that way of merging is on, so a task
    that takes it is refused here.

    Lock order, as in every other path: the DB write lock first, then REPO_LOCK. Both are released by the
    commit before the push and the branch clean-up, which write audit rows and so must not run under REPO_LOCK."""
    if not conn.in_transaction:
        db.begin_write(conn)
    try:
        with REPO_LOCK:
            if merge_on_github:
                _refuse_github_task(conn, project, task["id"])
            merged = _merge_task(conn, bus, project, task, actor_type=actor_type, actor_id=actor_id, auto_review=auto_review)
    finally:
        if conn.in_transaction:
            conn.rollback()  # an error before the commit: release the DB lock, keep nothing half written
    return _after_merge(conn, bus, project, task, merged, actor_type=actor_type, actor_id=actor_id)


def _refuse_github_task(conn, project: dict, tid: str) -> None:
    """A task that has a pull request, was built to get one or would get one now is never merged here, also when GitHub
    fails. So is one whose settings nobody can read. Read under the DB write lock."""
    task = tasks.get(conn, project["id"], tid)
    now = False if task["merges_on_github"] or task["pr_number"] else forge_flow.gets_pr(conn, project)
    if now is None:
        raise GateError(409, "MERGES_ON_GITHUB", f"task {tid} was not merged: moshpit cannot tell from "
                        "integrations.yaml if it is merged on GitHub. Fix the push section (push.task_branches and "
                        "push.branches must let task/* out), then ask for the merge again")
    if now or task["merges_on_github"] or task["pr_number"]:
        raise GateError(409, "MERGES_ON_GITHUB", f"task {tid} is merged by its pull request on GitHub, not here")


class NewGateNeeded(GateError):
    """The approval does not cover this merge, so a person decides on a new gate. Nothing was merged. `commit` is the
    one the approval was for."""

    def __init__(self, status: int, code: str, message: str, commit: str | None):
        super().__init__(status, code, message)
        self.commit = commit


class BranchMoved(NewGateNeeded):
    """The branch is not what the merge gate was approved for."""

    def __init__(self, tid: str, why: str, commit: str | None = None):
        super().__init__(409, "BRANCH_MOVED", f"task {tid}: {why}; a new merge gate is needed", commit)


class HumanOnly(NewGateNeeded):
    """Only a person may approve this merge, and somebody else did."""

    def __init__(self, tid: str, commit: str | None):
        super().__init__(403, "HUMAN_ONLY", f"task {tid}: this merge edits gate rules, dependencies or the project "
                         "setup; only the human can approve it", commit)


class CredentialFound(GateError):
    """A commit of the branch has a key or a seat credential. The branch can never be merged: the commit stays in it."""


def refuse_credentials(repo: str, main_sha: str, sha: str, task: dict) -> None:
    """Refuse a branch with a credential in any commit main lacks, also one that a later commit removes. Names the
    pattern and the commit, never the text. The API paths have no leading slash: a stuck cause hides absolute paths."""
    tid = task["id"]
    try:
        hit = push_scan.find_in_clone(repo, main_sha, sha)
    except push_scan.ScanFailed as e:
        raise GateError(409, "MERGE_SCAN_FAILED", f"task {tid}: {e.reason}") from None
    if hit:
        where = f" of item {task['item_id']}" if task.get("item_id") else ""
        raise CredentialFound(409, "MERGE_CREDENTIAL", (
            f"task {tid}: commit {hit.commit[:12]} has a credential ({hit.pattern}). This branch cannot be fixed: the "
            "commit stays in its history. If it is real, replace it at its provider now. If it is a fake one in a test, "
            "build it from parts. Then do the task again on a new branch, with two API calls: "
            f'1. POST tasks/{tid}/transition with {{"to": "cancelled"}}; '
            f'2. POST planning/start with a "note" that asks for the work of {tid}{where} again, as a new task with a '
            "new title"))


def only_a_person(repo: str, main_sha: str, sha: str, seen: merge_guard.Preview, worktree_dir: str,
                  approved: frozenset[bytes] = frozenset()) -> dict:
    """What of this merge only a person may take, as the payload of a gate; {} when there is nothing. One list for a
    merge of a task and for GitHub's main. The rules read the whole change; the files in `approved` leave only the
    result. No merge follows a conflict or a change of moshpit's own paths: those say what is wrong, a gate would not, so
    the project setup is not read then."""
    refused = seen.conflict or merge_guard.moshpit_paths(seen.changes, worktree_dir)
    found = {"gates_changed": hygiene.display_keys(hygiene.gates_changed(repo, main_sha, sha)),
             "dependency_files": hygiene.dependency_files(repo, main_sha, sha),
             **({} if refused else merge_guard.config_changes(repo, main_sha, seen, approved).payload())}
    return {k: v for k, v in found.items() if v or k.startswith("config_")}


def _approved_commit(repo: str, main: str, task: dict, approval: dict, worktree_dir: str) -> str:
    """The commit to merge: the branch head, checked against the approved gate. Under REPO_LOCK, so the commit
    checked is the commit merged (the merge takes this id, not the branch name). The rules are recomputed here, not
    taken from the payload: a gate raised some other way can lack them, and a lead or the auto rule must not decide
    a merge that edits gate rules, dependencies or the project setup. The gate also pins the head it was raised for."""
    tid, payload = task["id"], approval["payload"]
    sha = branch_sha(repo, task["branch"])
    main_sha = branch_sha(repo, main)  # an id: a tag named like the main branch must not stand in for it
    refuse_credentials(repo, main_sha, sha, task)  # first: the other refusals can open a new gate
    outside = hygiene.outside_owns(repo, main_sha, sha, hygiene.task_owns(task))
    found = only_a_person(repo, main_sha, sha, merge_guard.preview(repo, main_sha, sha), worktree_dir)
    rules, deps = found.pop("gates_changed", []), found.pop("dependency_files", [])
    if (rules or deps or found) and approval["decider_kind"] != "human":
        raise HumanOnly(tid, payload.get("head"))
    if not payload.get("head"):
        raise BranchMoved(tid, "the gate does not name the commit it was approved for")
    if payload["head"] != sha:
        raise BranchMoved(tid, "the branch has a new commit since the gate was approved")
    if (rules != (payload.get("gates_changed") or []) or deps != (payload.get("dependency_files") or [])
            or outside != (payload.get("outside_owns") or [])):
        raise BranchMoved(tid, "the gate did not show what this branch changes", sha)
    if any(payload.get(k) != v for k, v in found.items()):
        raise BranchMoved(tid, "the gate did not show this change of the project setup", sha)
    return sha


class MainMoved(GateError):
    """Main is not the commit the merge check of this card ran on. Nothing was merged: the check runs again first."""

    def __init__(self, tid: str, main: str):
        super().__init__(409, "MAIN_MOVED", f"task {tid}: {main} changed since the merge check of this branch")


CHECKED_AGAIN = "merge checked again"  # the audit row of a green check made for a card that had its yes or waited for it
_COMMIT = re.compile(r"[0-9a-f]{40,64}")


def record_checked(conn, pid: str, approval: dict, main_sha: str) -> None:
    """The merge check of the card's commit passed on `main_sha`. No commit here."""
    audit.record(conn, pid, CHECKED_AGAIN, "approval", approval["id"],
                 {"head": approval["payload"].get("head"), "main": main_sha}, actor_type="moshpit", actor_id="moshpit")


def checked_main(conn, pid: str, approval: dict) -> str | None:
    """The main commit on which the last green merge check of the card's commit ran: a later check's, else the card's
    own. A card raised again ran none: it has the one of the card before it, or None."""
    payload = approval["payload"]
    for r in conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND action = ? AND object_type = 'approval'"
                          " AND object_id = ? ORDER BY id DESC", (pid, CHECKED_AGAIN, approval["id"])):
        detail = json.loads(r["detail"])
        if detail.get("head") == payload.get("head"):
            return detail.get("main")
    return payload.get("checked_main") if payload.get("reopened") else payload.get("main_head")


def kept_check(conn, pid: str, tid: str, head_sha: str) -> str | None:
    """For a card raised again: the main of the last green check of `head_sha`, from the task's newest merge card."""
    last = conn.execute("SELECT id FROM approval WHERE project_id = ? AND task_id = ? AND gate = 'merge'"
                        " ORDER BY rowid DESC LIMIT 1", (pid, tid)).fetchone()
    card = approvals.get(conn, pid, last["id"]) if last else None
    return checked_main(conn, pid, card) if card and card["payload"].get("head") == head_sha else None


def _same_for_a_check(repo: str, checked: str, main_sha: str) -> bool:
    """Main moved from `checked` to `main_sha` only in files of `.moshpit/`, and not in the project settings: the
    check would run the same code and tests."""
    r = git_bytes(repo, "diff", "--name-only", "--no-renames", "-z", checked, main_sha, "--")
    if r.returncode != 0:
        return False
    return all(name.startswith(b".moshpit/") and name.lower() != b".moshpit/project.yaml"
               for name in r.stdout.split(b"\0") if name)


def require_checked_main(conn, project: dict, task: dict, approval: dict) -> None:
    """Only a main on which the card's merge check passed takes the merge. Call it under REPO_LOCK, so the main read
    here is the main that is merged into."""
    repo, main = project["repo_path"], project["main_branch"]
    main_sha, checked = branch_sha(repo, main), checked_main(conn, project["id"], approval)
    if checked == main_sha:
        return
    if not isinstance(checked, str) or not _COMMIT.fullmatch(checked) or not _same_for_a_check(repo, checked, main_sha):
        raise MainMoved(task["id"], main)


def require_review(conn, pid: str, tid: str, *, auto_review: bool) -> None:
    """The task has an approval that counts. Read for the request and again for the merge: a gate can be open, or have its
    yes, while the task is in a new round. Without automatic review a task that was never reviewed waits for its gate only."""
    said = reviewed.verdict(conn, pid, tid)
    if said == "changes":
        raise GateError(409, "REVIEW_CHANGES", f"task {tid}: the latest review asked for changes")
    if (said or auto_review) and not reviewed.approved(conn, pid, tid):
        raise GateError(409, "REVIEW_REQUIRED", f"task {tid} waits for the review of this round; its approval asks for the "
                        "merge again")


def _require_checks(conn, project: dict, task: dict, sha: str) -> None:
    """The commands can change while the gate is open, and only a commit whose checks are green is merged."""
    try:
        ok, why = checks.passing(conn, project, task, sha)
    except GateError as e:
        ok, why = False, e.message
    if not ok:
        raise GateError(409, "CHECKS_REQUIRED", f"task {task['id']}: {why}")


def _stuck(conn, bus, pid: str, tid: str, files: list[str], output: str) -> NoReturn:
    """The merge did not happen: the task is stuck, with the reason in the audit log."""
    cause = short_reason(output)  # the audit row and the reply carry this cleaned cause, never the raw output
    out = tasks.apply_transition(conn, pid, tid, "stuck", actor_type="moshpit", actor_id="moshpit",
                                 note=f"merge conflict in {', '.join(files) or 'unknown files'}", via="merge")
    audit.record(conn, pid, "merge conflict", "task", tid, {"files": files, "output": cause},
                 actor_type="moshpit", actor_id="moshpit")
    conn.commit()
    tasks.publish_task(bus, pid, out)
    publish(bus, pid, "merge", task_id=tid, outcome="conflict", files=files)
    if not files:
        raise GateError(409, "MERGE_FAILED", f"git merge failed: {cause}")
    raise MergeConflict(tid, files)


def _refuse_commondir(repo: str) -> None:
    if os.path.lexists(os.path.join(repo, ".git", "commondir")):  # git reads branches through it, whatever the env says
        raise GateError(409, "GIT_COMMONDIR", "the project repo has a .git/commondir file, which a main checkout never "
                        "has. Nothing was merged. Remove .git/commondir, then ask for the merge again")


class MergeStopped(Exception):
    """`git merge` ended with an error, and the checkout is as before. `files` are in conflict, `cause` is git's line."""

    def __init__(self, files: list[str], cause: str):
        super().__init__("the merge stopped")
        self.files, self.cause = files, cause


def _undo_merge(repo: str) -> None:
    """Undo the merge that moshpit's own call began. While another git holds the index, git 2.43 writes the merge state,
    changes no file and ends, and the abort cannot run either: then only the state goes. With files changed it stays: it
    tells the person what they are."""
    if git_bytes(repo, "merge", "--abort").returncode != 0:
        r = git(repo, "status", "--porcelain", "--untracked-files=no", check=False)
        if r.returncode == 0 and not r.stdout.strip():
            git_bytes(repo, "merge", "--quit")


def merge_checked(repo: str, main: str, sha: str, seen: merge_guard.Preview, *how: str) -> str:
    """`git merge <how> <sha>` into the checked out main, whose result must be the one the guard looked at (`seen`). The
    one merge call of moshpit. Returns main's new commit. Raises MergeStopped, and GateError when main is not, or not
    for sure, what was checked. Call it under REPO_LOCK, after `require_checkout`. Only a merge that this call started is
    undone. Output is read as bytes: a file name need not be text."""
    _refuse_commondir(repo)  # again: the preview takes a while
    started = not os.path.lexists(os.path.join(repo, ".git", "MERGE_HEAD"))  # else a person did, a moment ago
    r = git_bytes(repo, "-c", "user.name=moshpit", "-c", "user.email=moshpit@localhost",
                  "-c", f"branch.{main}.mergeOptions=", "merge", *how, sha)  # an option like `-s ours` would drop content
    if r.returncode != 0:
        _refuse_commondir(repo)  # git may have failed because of the file: say so, and leave the task in review
        files = git_bytes(repo, "diff", "--name-only", "-z", "--diff-filter=U").stdout.decode(errors="replace").split("\0")
        if started and head(repo, "MERGE_HEAD") == sha:  # else it is a merge of a person
            _undo_merge(repo)
        out = (r.stderr + b"\n" + r.stdout).decode(errors="replace")
        lines = [ln for ln in out.splitlines() if ln.strip()]  # both streams together, blank lines dropped: a rerere note on stderr must not hide a CONFLICT line on stdout, and a blank first line must not become the empty cause
        cause = next((ln for ln in lines if ln.startswith(("CONFLICT", "error:", "fatal:"))), lines[0] if lines else "")
        raise MergeStopped([f for f in files if f], cause)
    try:
        landed = git(repo, "merge-base", "--is-ancestor", sha, f"refs/heads/{main}", check=False).returncode == 0
        commit = head(repo)  # the merge itself may have brought in an entry for which git is not run
        tree = head(repo, "HEAD^{tree}")
    except GateError as e:
        raise GateError(e.status, e.code, f"{main} already has the merge commit, but what follows a merge is not done: "
                        f"try again after this. {e.message}") from e
    if not landed or commit is None or os.path.lexists(os.path.join(repo, ".git", "commondir")):
        raise GateError(409, "GIT_COMMONDIR", f"{main} may not have the merge: a .git/commondir file appeared in the "
                        "project repo, or the branch moved. Remove .git/commondir if it is there, look at `git status`, "
                        "then try again")
    if tree != seen.tree:
        raise GateError(409, "MERGE_DIFFERS", f"{main} has the merge {commit[:12]}, but its files are not the ones moshpit "
                        f"checked. Look at `git show {commit[:12]}` in the project repo")
    return commit


UNFINISHED = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD")  # git keeps one while a person is at it


def require_checkout(repo: str, main: str) -> None:
    """The project's own checkout can take a merge: it is on main, with no uncommitted change and no merge that a person
    has not finished. Call it under REPO_LOCK."""
    _refuse_commondir(repo)
    cur = git(repo, "symbolic-ref", "-q", "HEAD", check=False).stdout.strip()  # a full ref name: no tag can match it
    if cur != f"refs/heads/{main}":
        raise GateError(409, "WRONG_BRANCH", f"the project repo is on '{cur.removeprefix('refs/heads/') or 'no branch'}', "
                        f"not '{main}'; check out {main} first")
    if git(repo, "status", "--porcelain", "--untracked-files=no").stdout.strip():
        raise GateError(409, "REPO_DIRTY", "the project repo has uncommitted changes to tracked files; commit or stash them")
    for name in UNFINISHED:  # its result can be equal to main, so `git status` lists no file
        if os.path.lexists(os.path.join(repo, ".git", name)):
            what = name.removesuffix("_HEAD").lower().replace("_", "-")
            raise GateError(409, "REPO_DIRTY", f"a {what} in the project repo is not finished; commit it, or undo it with "
                            f"`git {what} --abort`")


def approved_to_merge(conn, project: dict, task: dict, approval: dict, *, actor_type: str, actor_id: str,
                      auto_review: bool) -> tuple[str, bool]:
    """The rules of a merge that hold for both ways of merging: (the commit to merge, the project keeps merged branches).
    Call it in a DB write transaction and under REPO_LOCK."""
    repo, tid = project["repo_path"], task["id"]
    main = project["main_branch"]
    require_checkout(repo, main)
    # Read the opt-out from main BEFORE the merge, so a task cannot switch it on for itself (review of #17).
    try:
        keep = keep_branches(conn, project, actor_type, actor_id)
    except Exception:
        keep = False
    require_review(conn, project["id"], tid, auto_review=auto_review)
    sha = _approved_commit(repo, main, task, approval, project["worktree_dir"])
    _require_checks(conn, project, task, sha)
    changed = acceptance.tests_changed(conn, project, task, approval["payload"].get("tests_with")) or \
        scenario_change.unpinned(conn, project, tid, approval["payload"].get("scenario_changes"))
    if changed:
        raise GateError(409, "TESTS_CHANGED", f"task {tid}: {changed}. Nothing was merged; ask for the merge again "
                        "after their review")
    return sha, keep


class TestsRefused(GateError):
    """What a test task adds for a wanted change cannot go to main as it is. `task` is that test task: it repairs it."""

    def __init__(self, code: str, message: str, task: str):
        super().__init__(409, code, message)
        self.task = task


def with_new_tests(conn, project: dict, tid: str, main_sha: str, sha: str, pinned: list[dict] | None) -> str:
    """The commit a merge of the task takes: `sha`, or with wanted scenario changes a commit that holds main with `sha`
    merged, their new tests and their scenario files, so that one merge commit brings all of it. What a test task adds
    goes through the checks of a branch first, and a finding names that task."""
    if not pinned:
        return sha
    repo, pid, main = project["repo_path"], project["id"], project["main_branch"]
    for p in pinned:
        writer = scenario_change.test_task_of(conn, pid, p["id"])
        try:
            scenario_change.require_files(repo, p, writer)
        except GateError as e:
            if e.code != "TESTS_REMOVED":
                raise
            raise TestsRefused(e.code, e.message, writer) from None
    files = scenario_change.scenario_files(conn, project, pinned)
    if scenario_change.already_on_main(repo, main_sha, pinned, files):
        return sha
    merged = merge_guard.preview(repo, main_sha, sha)
    if merged.conflict:  # the merge itself says so, as for any branch
        return sha
    plain = scenario_change.build(repo, merged.tree, [sha, main_sha], [], {}, f"Merge of {tid} with {main}")
    for p in pinned:
        writer = scenario_change.test_task_of(conn, pid, p["id"])
        mine = [(path, p["commit"]) for path in scenario_change.pinned_paths(p)]
        try:
            for path, commit in mine:
                scenario_change.require_current(repo, main_sha, path, commit, writer)
        except GateError as e:
            if e.code != "TESTS_BEHIND":  # git itself failed: nothing the test task can repair
                raise
            raise TestsRefused(e.code, e.message, writer) from None
        added = scenario_change.build(repo, plain, [plain], mine, {}, f"New tests of {p['id']}")
        said = f"task {tid}: the new tests of test task {writer} cannot go to {main}"
        try:
            refuse_credentials(repo, plain, added, {"id": writer})
        except GateError as e:
            raise GateError(409, e.code, f"{said}. {e.message}") from None
        found = hygiene.scan(repo, plain, added, hygiene.attribution_rule_on(project))["blockers"]
        found += [f"not a plain test file: {path}" for path in hygiene.display_keys(
            scenario_change.not_plain(repo, plain, added))]
        only = only_a_person(repo, plain, added, merge_guard.preview(repo, plain, added), project["worktree_dir"])
        found += [f"a test may not bring {path}" for k in ("gates_changed", "dependency_files") for path in only.get(k, [])]
        if found:
            raise TestsRefused("MERGE_HYGIENE", f"{said}: {'; '.join(found)[:800]}. Send {writer} back to fix them",
                               writer)
    items = ", ".join(p["item"] for p in pinned if p["item"])
    return scenario_change.build(repo, plain, [sha, main_sha],
                                 [(path, p["commit"]) for p in pinned for path in scenario_change.pinned_paths(p)], files,
                                 f"Change the scenarios of {items} for {tid}" if items else
                                 f"Change tests of the project for {tid}")


def approved_gate(conn, pid: str, tid: str) -> dict:
    """The task's latest merge gate, which must be approved."""
    latest = conn.execute("SELECT id, status FROM approval WHERE project_id = ? AND task_id = ? AND gate = 'merge'"
                          " ORDER BY rowid DESC LIMIT 1", (pid, tid)).fetchone()
    if not latest or latest["status"] != "approved":
        raise GateError(409, "GATE_REQUIRED", f"task {tid} needs an approved merge gate")
    return approvals.get(conn, pid, latest["id"])


def _merge_task(conn, bus, project: dict, task: dict, *, actor_type: str, actor_id: str, auto_review: bool) -> dict:
    """The part under both locks: checks, git merge, the DB write, the worktree. Ends with a commit."""
    pid, repo, tid = project["id"], project["repo_path"], task["id"]
    if task["status"] != "review":
        raise GateError(409, "NOT_IN_REVIEW", f"task {tid} is {task['status']}, not in review")
    approval = approved_gate(conn, pid, tid)
    main = project["main_branch"]
    sha, keep = approved_to_merge(conn, project, task, approval, actor_type=actor_type, actor_id=actor_id,
                                  auto_review=auto_review)
    require_checked_main(conn, project, task, approval)
    main_sha, pinned = branch_sha(repo, main), approval["payload"].get("scenario_changes")
    sha = with_new_tests(conn, project, tid, main_sha, sha, pinned)
    seen = merge_guard.check(repo, main_sha, sha, project["worktree_dir"], tid)
    if seen.conflict:  # never started, so there is nothing to undo
        _stuck(conn, bus, pid, tid, seen.files, seen.reason)
    msg = scrub_paths(f"Merge {task['branch']}: {task['title']}")
    try:
        merge_commit = merge_checked(repo, main, sha, seen, "--no-ff", "-m", msg)
    except MergeStopped as e:
        _stuck(conn, bus, pid, tid, e.files, e.cause)
    scenario_change.record_merged(conn, project, tid, pinned)
    return finish_merged(conn, project, task, merge_commit, keep=keep, actor_type=actor_type, actor_id=actor_id)


def finish_merged(conn, project: dict, task: dict, merge_commit: str, *, keep: bool, actor_type: str,
                  actor_id: str) -> dict:
    """The task whose commit the project's main has now, in `merge_commit`, is done, and its worktree goes. `keep`: the
    project keeps merged branches, read before the merge. Call it in a DB write transaction and under REPO_LOCK; it
    commits. `clean_up_merged` follows.

    The caller makes sure, under the same locks, that the task is still in review (else this raises and the task never
    finishes) and that its branch and folder hold nothing newer than what was merged: the worktree is removed by
    force."""
    pid, repo, tid = project["id"], project["repo_path"], task["id"]
    out = tasks.apply_transition(conn, pid, tid, "done", actor_type=actor_type, actor_id=actor_id,
                                 note=f"merged as {merge_commit[:8]}", via="gate")
    audit.record(conn, pid, "merged task", "task", tid, {"commit": merge_commit, "branch": task["branch"]},
                 actor_type=actor_type, actor_id=actor_id)
    team_findings.merged(conn, pid, tid, merge_commit)
    known_red.merged(conn, pid, tid)
    removed = True
    try:
        folders = WorktreeManager(repo, project["worktree_dir"], project["main_branch"])
        if folders.is_own(tid):  # git lists no worktree there; the approved commit is in the project
            folders.remove_own(tid)
        else:
            folders.remove(tid, force=True)
        conn.execute("UPDATE task SET worktree_path = NULL WHERE project_id = ? AND id = ?", (pid, tid))
    except WorktreeError:
        removed = False  # the merge is done; a leftover worktree is reported, not fatal
    conn.commit()
    return {"out": out, "merge_commit": merge_commit, "removed": removed, "keep": keep}


def clean_up_merged(conn, bus, project: dict, task: dict, merged: dict, *, actor_type: str, actor_id: str) -> dict:
    """Publish a finished merge and delete the task branch in the project. No REPO_LOCK: the branch-delete audit row is
    written, and committed before this returns. `merged` is from `finish_merged`. Returns what happened to the branches."""
    pid, tid = project["id"], task["id"]
    out, merge_commit, removed, keep = merged["out"], merged["merge_commit"], merged["removed"], merged["keep"]
    tasks.publish_task(bus, pid, out)
    publish(bus, pid, "merge", task_id=tid, outcome="merged", commit=merge_commit)
    sync.reread_commands(conn, project, f"{merge_commit}^1", merge_commit)
    # Only a removed worktree frees the branch for deletion; a leftover one keeps it checked out.
    try:  # the merge is done: nothing below may fail it
        branches = _delete_branches(conn, bus, project, task, keep=keep, actor_type=actor_type,
                                    actor_id=actor_id) if removed else {"local": "skipped"}
    except Exception as e:
        branches = {"local": "failed", "error": short_reason(f"{type(e).__name__}: {e}")}
    conn.commit()  # the audit row above opened a write transaction; end it before a slow push
    return branches


def delete_remote(conn, project: dict, task: dict, branches: dict, *, actor_type: str, actor_id: str) -> None:
    """Delete the task branch on the server too. Call it only when the server's main has the merge and `branches["local"]`
    is "deleted": a project that keeps its branches keeps them on the server too. Adds the outcome to `branches`."""
    try:
        branches["remote"] = push.delete_remote_branch(conn, project, task["branch"], actor_type=actor_type,
                                                       actor_id=actor_id)["outcome"]
    except Exception as e:
        branches["remote"] = "failed"
        branches["error"] = short_reason(f"{type(e).__name__}: {e}")


def _after_merge(conn, bus, project: dict, task: dict, merged: dict, *, actor_type: str, actor_id: str) -> dict:
    """What follows a merge made here: clean up, then push main. No DB write lock is held across a push: the push and
    the remote delete write their audit row only after the network call."""
    pid, tid = project["id"], task["id"]
    branches = clean_up_merged(conn, bus, project, task, merged, actor_type=actor_type, actor_id=actor_id)
    pushed = push.push_after_merge(conn, bus, project, merged["merge_commit"], actor_type=actor_type, actor_id=actor_id)
    if branches["local"] == "deleted" and pushed.get("outcome") == "pushed":
        delete_remote(conn, project, task, branches, actor_type=actor_type, actor_id=actor_id)
    conn.commit()
    return {"task": tasks.get(conn, pid, tid), "merge_commit": merged["merge_commit"],
            "worktree_removed": merged["removed"], "push": pushed, "branches": branches}
