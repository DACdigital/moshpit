"""Run the project's test command (and the role's eval command) in a task worktree and store the results."""

import logging
import os
import secrets
import shlex
import threading
import time
from pathlib import Path

from moshpit import audit, commands, db, gitsafe, sandbox
from moshpit.flow import acceptance, mobilecheck
from moshpit.flow.discovery import publish
from moshpit.gates.errors import GateError
from moshpit.safe_read import ReadError, rmtree_under, write_bytes_under
from moshpit.worktree import SETUP_TIMEOUT_S, SetupFailed, WorktreeManager

log = logging.getLogger(__name__)

branch_sha = gitsafe.branch_sha  # pinned: no git is started in an agent's worktree to find a commit

TIMEOUT_S = 900
LOG_TAIL = 4000


def runnable(conn, pid: str, name: str) -> list[str] | None:
    """commands.runnable, with a refusal as a GateError."""
    try:
        return commands.runnable(conn, pid, name)
    except commands.CommandError as e:
        raise GateError(409, e.code, e.message)


def eval_for(conn, pid: str, task: dict) -> list[str] | None:
    """The eval command of the task's role (agentic engineer), if it has one."""
    return runnable(conn, pid, f"eval:{task['role_id']}") if task.get("role_id") else None


def commands_for(conn, pid: str, task: dict) -> list[tuple[str, list[str]]]:
    """(kind, argv) of what the checks of this task run, in order. Refuses when one is missing or not accepted yet."""
    test, ev = runnable(conn, pid, "test"), eval_for(conn, pid, task)
    if test is None:
        raise GateError(422, "NO_TEST_COMMAND", "the project has no test_command in project.yaml")
    return [("tests", test)] + ([("eval", ev)] if ev else [])


def merge_commands(conn, project: dict, task: dict, acceptance_spec: dict | None) -> dict:
    """The arguments of `merged_with_main` that name a command: `test`, `acceptance_spec` and `mobile_spec`, each with
    the accepted command. Refuses when one of them is not accepted yet, or is in the file and no sync has read it."""
    pid = project["id"]
    test = dict(commands_for(conn, pid, task))["tests"]

    def accepted(name: str, spec: dict) -> list[str] | None:
        argv = runnable(conn, pid, name)
        if argv is None and spec["offers_command"]:
            raise GateError(409, "COMMAND_NOT_ACCEPTED", commands.unread(name))
        return argv
    if acceptance_spec:
        command = accepted("acceptance", acceptance_spec) or acceptance.default_command(test)
        if command is None:
            raise GateError(409, "NO_ACCEPTANCE_COMMAND", acceptance.no_command(test))
        acceptance_spec = {**acceptance_spec, "command": command}
    mobile = mobilecheck.plan(conn, project, task)
    if mobile and mobile["config"]:
        start = accepted("mobile_start", mobile)
        mobile = {**mobile, "start": start} if start else mobilecheck.NOT_CONFIGURED
    setup = runnable(conn, pid, "setup")
    return {"test": test, "acceptance_spec": acceptance_spec, "mobile_spec": mobile,
            **({"setup": setup} if setup else {})}


def require_worktree(project: dict, task: dict, what: str) -> Path:
    """The task's worktree folder. Without it nothing is checked: refused, with the command that brings it back from the
    task branch. (A new start cannot: it makes a worktree only for a task that has none, on a new branch.)"""
    wt = task.get("worktree_path")
    if wt and Path(wt).is_dir():
        return Path(wt)
    said = f"task {task['id']}: {what}, because its worktree folder is gone"
    if wt and task.get("branch"):
        said += (". The commits are still on its branch. In the project folder run: git worktree add -f "
                 + shlex.join([os.path.relpath(wt, project["repo_path"]), task["branch"]]))
    raise GateError(409, "NO_WORKTREE", said)


def run_checks(conn, bus, project: dict, task: dict, data_dir: Path, *, timeout: int = TIMEOUT_S) -> list[dict]:
    """Run tests, then the eval if the role has one. Blocking: call it from a thread. Returns the stored results."""
    pid = project["id"]
    wt = require_worktree(project, task, "the checks did not run")
    cmds = commands_for(conn, pid, task)
    if acceptance.is_test_task(conn, project, task):  # no code yet: its merge check runs the tests
        cmds = [c for c in cmds if c[0] != "tests"]
    if not cmds:
        return []
    setup = runnable(conn, pid, "setup")
    repo = project["repo_path"]
    # The commit is resolved from the main repo before the run, and the run sees exactly it, in a scratch checkout.
    # Nothing asks git for HEAD afterwards inside a tree the agent can write.
    commit = branch_sha(repo, task["branch"])
    scratch = Path(wt).parent / f"_test-{task['id']}-{secrets.token_hex(4)}"
    with _repo_lock(repo):
        r = gitsafe.run(repo, "worktree", "add", "--detach", str(scratch), commit)
    if r.returncode != 0:
        raise GateError(409, "GIT_FAILED", f"git worktree add failed: {(r.stderr or r.stdout).strip()[:300]}")
    try:
        try:
            run_setup(project, scratch, setup)
        except SetupFailed as e:  # not a test result: nothing of the branch was tested
            raise setup_refused(data_dir, task, e) from None
        return _run_cmds(conn, bus, project, task, data_dir, cmds, scratch, commit, timeout)
    finally:
        with _repo_lock(repo):
            gitsafe.run(repo, "worktree", "remove", "--force", str(scratch))
        _remove_scratch(repo, scratch)


def run_setup(project: dict, checkout: Path, setup: list[str] | None) -> None:
    """The accepted setup command in a fresh checkout of a check, as in a task folder: it has the network, the commands
    after it have none. Raises SetupFailed."""
    WorktreeManager(project["repo_path"], setup=setup).run_setup(checkout)


def setup_refused(data_dir: Path, task: dict, e: SetupFailed) -> GateError:
    """The refusal of a check whose setup failed. The output goes to a log in the data folder only: agents read the
    refusal, and they read no output of a setup command."""
    try:
        name = write_log(data_dir, task["id"], "setup", f"{e.said}\n{e.output}").name
        where = f"the log is tests/{task['id']}/{name} in moshpit's data folder"
    except ReadError:
        where = "its log could not be saved"
    return GateError(409, "SETUP_FAILED", f"the setup failed before the tests, so nothing was tested: {e.said}; {where}")


def _remove_scratch(repo: Path | str, path: Path) -> None:
    """Remove what git left of a scratch checkout. No link below the repo is followed: with one on the way, or for a
    path outside the repo, nothing is removed and the log says so."""
    root = Path(repo).resolve()
    try:
        rmtree_under(root, path.parent.relative_to(root).parts, path.name)
    except ReadError as e:
        log.warning("scratch checkout cleanup skipped: %s", e)
    except ValueError:  # relative_to: its text holds both paths
        log.warning("scratch checkout cleanup skipped: it is outside the repo")


def write_log(data_dir: Path, tid: str, kind: str, text: str) -> Path:
    """A check's log in the data folder. ReadError when a link or a file is in place of its folder."""
    log = Path(data_dir) / "tests" / tid / f"{db.now().replace(':', '')}-{kind}.log"
    Path(data_dir).mkdir(parents=True, exist_ok=True)  # the operator's folder, the root of the write
    write_bytes_under(data_dir, ("tests", tid), log.name, text.encode())
    return log


def store_result(conn, bus, project: dict, task: dict, data_dir: Path, *, kind: str, cmd: list[str], commit: str,
                 outcome: str, exit_code: int | None, text: str) -> str:
    """One row of test_result with its log and audit row. Returns the row's uid."""
    pid = project["id"]
    try:
        log = write_log(data_dir, task["id"], kind, text)
    except ReadError:
        raise GateError(409, "LOG_NOT_SAVED", "the check log could not be saved: there is a link or a file in place "
                        "of its folder in the data folder") from None
    uid = db.new_uid()
    conn.execute("INSERT INTO test_result (project_id, uid, task_id, kind, command, commit_sha, outcome, exit_code,"
                 " log_ref, ran_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                 (pid, uid, task["id"], kind, shlex.join(cmd), commit, outcome, exit_code, str(log), db.now()))
    audit.record(conn, pid, f"ran {kind}", "task", task["id"], {"outcome": outcome, "commit": commit},
                 actor_type="moshpit", actor_id="moshpit")
    conn.commit()
    publish(bus, pid, "tests", task_id=task["id"], check=kind, outcome=outcome)
    return uid


def _run_cmds(conn, bus, project: dict, task: dict, data_dir: Path, cmds: list, cwd: Path, commit: str,
              timeout: int) -> list[dict]:
    out = []
    for kind, cmd in cmds:
        r = sandbox.run_project_command(cmd, kind="test", cwd=cwd, timeout=timeout, data_dir=data_dir,
                                        repo=project["repo_path"])
        if r.limit:
            outcome, code, text = "error", None, f"{r.reason}\n{r.output}"
        else:
            outcome, code, text = ("pass" if r.returncode == 0 else "fail"), r.returncode, r.output
        uid = store_result(conn, bus, project, task, data_dir, kind=kind, cmd=cmd, commit=commit, outcome=outcome,
                           exit_code=code, text=text)
        out.append({"uid": uid, "kind": kind, "outcome": outcome, "exit_code": code, "log_tail": text[-LOG_TAIL:]})
        if outcome != "pass":
            break  # no eval when the tests fail
    return out


def merged_with_main(project: dict, task: dict, *, test: list[str] | None, timeout: int = TIMEOUT_S, acceptance_spec: dict | None = None,
                     data_dir: Path | None = None, mobile_spec: dict | None = None,
                     main_sha: str | None = None, head_sha: str | None = None, setup: list[str] | None = None) -> dict:
    """Merge the task branch into the current main in a scratch worktree and run the tests there.
    Each branch can pass alone and still clash with what main got since it started. Blocking: call it from a thread.
    `test` is the accepted test command; None checks only the merge.
    The scratch worktree sits next to the task worktrees, so a relative test command works the same.
    `merge_commands` gives the three arguments that name a command.
    with `acceptance_spec` (see acceptance.should_run) and `data_dir`, the item's acceptance tests run too
    when the tests pass; a failing scenario gives reason "acceptance_fail" and `scenarios` in the result.
    with `setup` (the accepted setup command) the merged checkout is set up first, with the network; a failure gives
    reason "setup_fail" with `message` (no output) and the output in `log_tail`: nothing of the branch was tested.
    with `mobile_spec` (see mobilecheck.plan) the mobile check runs after the tests; findings give reason
    "mobile_fail" and `findings`. Warnings (not configured, no browser) come back in `warnings` and do not fail."""
    repo = project["repo_path"]
    # Commit ids, not names: a tag named like a branch would win. The caller passes the ids its gate pins.
    main = main_sha or branch_sha(repo, project["main_branch"])
    branch = head_sha or branch_sha(repo, task["branch"])
    base = Path(task["worktree_path"]).parent
    wt = base / f"_merge-{task['id']}-{secrets.token_hex(4)}"  # one path per call: two checks never share a worktree

    def git(*args, cwd=None):
        return gitsafe.run(repo, *args, cwd=cwd)  # pinned git dirs, fsmonitor and hooks off

    with _repo_lock(repo):  # add, remove and prune of one repo take turns: they all write its .git/worktrees
        _remove_stale(repo, base, task["id"], timeout + 300, git)  # margin for a slow merge
        r = git("worktree", "add", "--detach", str(wt), main)
    if r.returncode != 0:
        return {"ok": False, "reason": "error", "log_tail": (r.stdout + r.stderr)[-LOG_TAIL:]}
    try:
        r = git("-c", "user.name=moshpit", "-c", "user.email=moshpit@localhost", "merge", "--no-ff", "--no-edit",
                branch, cwd=wt)
        if r.returncode != 0:
            files = git("diff", "--name-only", "--diff-filter=U", cwd=wt).stdout.split()
            git("merge", "--abort", cwd=wt)
            return {"ok": False, "reason": "conflict", "files": files, "log_tail": (r.stdout + r.stderr)[-LOG_TAIL:]}
        tests = (acceptance_spec or {}).get("tests")  # the reviewed, unmerged branch of the test task
        extras = [branch_sha(repo, b) for b in (acceptance_spec or {}).get("extra") or []]  # finished tasks of the item
        for extra in extras + ([tests["commit"]] if tests else []):
            r = git("-c", "user.name=moshpit", "-c", "user.email=moshpit@localhost", "merge", "--no-ff", "--no-edit",
                    extra, cwd=wt)
            if r.returncode != 0:
                files = git("diff", "--name-only", "--diff-filter=U", cwd=wt).stdout.split()
                git("merge", "--abort", cwd=wt)
                return {"ok": False, "reason": "conflict", "files": files, "log_tail": (r.stdout + r.stderr)[-LOG_TAIL:],
                        **({"tests_conflict": True} if tests and extra == tests["commit"] else {})}
        merged = git("rev-parse", "HEAD", cwd=wt).stdout.strip()  # now, before any project command runs in `wt`
        try:
            run_setup(project, wt, setup)
        except SetupFailed as e:
            return {"ok": False, "reason": "setup_fail", "message": e.said, "log_tail": e.output}
        text = ""
        if test:
            t = sandbox.run_project_command(test, kind="merge_check", cwd=wt, timeout=timeout,
                                            data_dir=data_dir, repo=repo)
            ok, text = t.ok, (t.reason if t.limit else t.output)
            if not ok:
                return {"ok": False, "reason": "tests_fail", "log_tail": text[-LOG_TAIL:]}
        if acceptance_spec and data_dir and not (wt / "tests" / "acceptance" / acceptance_spec["item"]).is_dir():
            return {"ok": False, "reason": "acceptance_missing", "item": acceptance_spec["item"],
                    "log_tail": f"tests/acceptance/{acceptance_spec['item']}/ is missing in the merged tree"}
        warnings = list((mobile_spec or {}).get("warnings") or [])
        mobile_ran = False
        if mobile_spec and mobile_spec.get("config"):
            m = mobilecheck.run_project(mobile_spec, wt, repo=repo, timeout=timeout)
            mobile_ran = m["status"] == "pass"
            if m["status"] == "fail":
                return {"ok": False, "reason": "mobile_fail", "findings": m["findings"], "message": m["message"],
                        "start_failed": bool(m.get("start_failed")), "log_tail": ""}
            if m["status"] == "skipped":
                warnings.append(m["message"])
        extra = {"warnings": warnings} if warnings else {}
        if mobile_ran:
            extra["mobile_checked"] = True  # someone then decides: this pass is not a final approval (human_only)
        if acceptance_spec and data_dir:
            a = acceptance.run(project, acceptance_spec, wt, data_dir, task_id=task["id"], commit=merged,
                               timeout=timeout)
            if not a["ok"]:
                return {"ok": False, "reason": "acceptance_fail", "item": acceptance_spec["item"], "scenarios": a["scenarios"],
                        "log_tail": a["log_tail"][-LOG_TAIL:], **extra}
            return {"ok": True, "reason": "acceptance_pass", "scenarios": a["scenarios"], "log_tail": text[-LOG_TAIL:],
                    **extra}
        if not test:
            return {"ok": True, "reason": "merged", **extra}
        return {"ok": True, "reason": "tests_pass", "log_tail": text[-LOG_TAIL:], **extra}
    finally:
        with _repo_lock(repo):
            git("worktree", "remove", "--force", str(wt))
        _remove_scratch(repo, wt)


_repo_locks: dict[str, threading.Lock] = {}
_repo_locks_guard = threading.Lock()


def _repo_lock(repo) -> threading.Lock:
    """One lock per repo path, for the git commands that change the repo's worktree list."""
    key = str(Path(repo).resolve())
    with _repo_locks_guard:
        return _repo_locks.setdefault(key, threading.Lock())


def _remove_stale(repo: Path | str, base: Path, tid: str, max_age_s: float, git) -> None:
    """Delete scratch worktrees of this task (merge checks and test runs) left by a crash. A running check is younger
    than the timeout, so it stays. A test run holds up to two commands (tests, then eval): its age limit is double."""
    now = time.time()
    olds = [(p, max_age_s + SETUP_TIMEOUT_S) for p in [base / f"_merge-{tid}", *base.glob(f"_merge-{tid}-*")]]
    olds += [(p, 2 * max_age_s + SETUP_TIMEOUT_S) for p in base.glob(f"_test-{tid}-*")]
    for old, age in olds:
        try:
            if old.is_dir() and old.stat().st_mtime < now - age:
                git("worktree", "remove", "--force", str(old))
                _remove_scratch(repo, old)
        except OSError:
            continue
    git("worktree", "prune")


def latest(conn, pid: str, task_id: str) -> dict[str, dict]:
    """Newest result per kind."""
    out: dict[str, dict] = {}
    for r in conn.execute("SELECT * FROM test_result WHERE project_id = ? AND task_id = ? ORDER BY rowid", (pid, task_id)):
        out[r["kind"]] = dict(r)
    return out


def failed_runs(conn, pid: str, task_id: str) -> int:
    return conn.execute("SELECT COUNT(*) AS n FROM test_result WHERE project_id = ? AND task_id = ? AND kind = 'tests'"
                        " AND outcome != 'pass'", (pid, task_id)).fetchone()["n"]


def passing(conn, project: dict, task: dict, head: str | None = None, *, at_merge_check: bool = False
            ) -> tuple[bool, str]:
    """True when the latest results pass on the branch's current commit and the eval (if any) passed too, each one from
    the command that is accepted now. `head` is the commit to judge when the caller has pinned one.
    `at_merge_check`: the tests of this task are run by the merge check that follows, so none is asked for here."""
    pid = project["id"]
    res = latest(conn, pid, task["id"])
    try:
        need = commands_for(conn, pid, task)
    except GateError as e:
        return False, e.message
    if at_merge_check:
        need = [c for c in need if c[0] != "tests"]
    cur = head or (branch_sha(project["repo_path"], task["branch"]) if task.get("branch") else None)  # main repo's refs
    for kind, argv in need:
        r = res.get(kind)
        if not r:
            return False, f"no {kind} result yet"
        if r["outcome"] != "pass":
            return False, f"the latest {kind} run did not pass"
        if cur and r["commit_sha"] != cur:
            return False, f"the {kind} result is for an older commit; run it again"
        if r["command"] != shlex.join(argv):
            return False, f"the {kind} result is from another command; run it again"
    return True, ""
