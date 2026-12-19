"""Run the project's test command (and the role's eval command) in a task worktree and store the results."""

import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path

from moshpit import audit, db
from moshpit.flow import acceptance, mobilecheck
from moshpit.flow.discovery import publish
from moshpit.flow.gitio import branch_sha, head
from moshpit.gates.errors import GateError
from moshpit.privacy import git_env, project_env

TIMEOUT_S = 900
LOG_TAIL = 4000


def eval_command_for(conn, pid: str, task: dict) -> str | None:
    """The eval command of the task's role (agentic engineer), if the role sets one."""
    if not task.get("role_id"):
        return None
    row = conn.execute("SELECT eval_command FROM role WHERE project_id = ? AND id = ?", (pid, task["role_id"])).fetchone()
    return row["eval_command"] if row else None


def run_checks(conn, bus, project: dict, task: dict, data_dir: Path, *, timeout: int = TIMEOUT_S) -> list[dict]:
    """Run tests, then the eval if the role has one. Blocking: call it from a thread. Returns the stored results."""
    pid = project["id"]
    wt = task.get("worktree_path")
    if not wt or not Path(wt).is_dir():
        raise GateError(409, "NO_WORKTREE", f"task {task['id']} has no worktree")
    cmds = []
    if not project.get("test_command"):
        raise GateError(422, "NO_TEST_COMMAND", "the project has no test_command in project.yaml")
    cmds.append(("tests", project["test_command"]))
    ev = eval_command_for(conn, pid, task)
    if ev:
        cmds.append(("eval", ev))
    commit = head(wt)
    out = []
    for kind, cmd in cmds:
        try:
            r = subprocess.run(cmd, shell=True, cwd=wt, capture_output=True, text=True, timeout=timeout,
                               env=project_env())
            outcome, code, text = ("pass" if r.returncode == 0 else "fail"), r.returncode, r.stdout + r.stderr
        except subprocess.TimeoutExpired as e:
            outcome, code, text = "error", None, f"timed out after {timeout}s\n{(e.stdout or b'').decode(errors='ignore')}"
        log = Path(data_dir) / "tests" / task["id"] / f"{db.now().replace(':', '')}-{kind}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(text)
        uid = db.new_uid()
        conn.execute("INSERT INTO test_result (project_id, uid, task_id, kind, command, commit_sha, outcome, exit_code,"
                     " log_ref, ran_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (pid, uid, task["id"], kind, cmd, commit, outcome, code, str(log), db.now()))
        audit.record(conn, pid, f"ran {kind}", "task", task["id"], {"outcome": outcome, "commit": commit},
                     actor_type="moshpit", actor_id="moshpit")
        conn.commit()
        out.append({"uid": uid, "kind": kind, "outcome": outcome, "exit_code": code, "log_tail": text[-LOG_TAIL:]})
        publish(bus, pid, "tests", task_id=task["id"], check=kind, outcome=outcome)
        if outcome != "pass":
            break  # no eval when the tests fail
    return out


def merged_with_main(project: dict, task: dict, *, timeout: int = TIMEOUT_S, acceptance_spec: dict | None = None,
                     data_dir: Path | None = None, mobile_spec: dict | None = None,
                     main_sha: str | None = None, head_sha: str | None = None) -> dict:
    """Merge the task branch into the current main in a scratch worktree and run the tests there.
    Each branch can pass alone and still clash with what main got since it started. Blocking: call it from a thread.
    The scratch worktree sits next to the task worktrees, so a relative test command works the same.
    with `acceptance_spec` (see acceptance.should_run) and `data_dir`, the item's acceptance tests run too
    when the tests pass; a failing scenario gives reason "acceptance_fail" and `scenarios` in the result.
    with `mobile_spec` (see mobilecheck.plan) the mobile check runs after the tests; findings give reason
    "mobile_fail" and `findings`. Warnings (not configured, no browser) come back in `warnings` and do not fail."""
    repo = project["repo_path"]
    # Commit ids, not names: a tag named like a branch would win. The caller passes the ids its gate pins.
    main = main_sha or branch_sha(repo, project["main_branch"])
    branch = head_sha or branch_sha(repo, task["branch"])
    base = Path(task["worktree_path"]).parent
    wt = base / f"_merge-{task['id']}-{secrets.token_hex(4)}"  # one path per call: two checks never share a worktree

    def git(*args, cwd=None):
        return subprocess.run(["git", "-C", str(cwd or repo), *args], capture_output=True, text=True, env=git_env())

    with _repo_lock(repo):  # add, remove and prune of one repo take turns: they all write its .git/worktrees
        _remove_stale(base, task["id"], timeout + 300, git)  # margin for a slow merge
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
        for extra in (acceptance_spec or {}).get("extra") or []:  # finished tasks of the same item: one whole feature
            extra = branch_sha(repo, extra)
            r = git("-c", "user.name=moshpit", "-c", "user.email=moshpit@localhost", "merge", "--no-ff", "--no-edit",
                    extra, cwd=wt)
            if r.returncode != 0:
                files = git("diff", "--name-only", "--diff-filter=U", cwd=wt).stdout.split()
                git("merge", "--abort", cwd=wt)
                return {"ok": False, "reason": "conflict", "files": files, "log_tail": (r.stdout + r.stderr)[-LOG_TAIL:]}
        text = ""
        if project.get("test_command"):
            try:
                t = subprocess.run(project["test_command"], shell=True, cwd=wt, capture_output=True, text=True,
                                   timeout=timeout, env=project_env())
                ok, text = t.returncode == 0, t.stdout + t.stderr
            except subprocess.TimeoutExpired:
                ok, text = False, f"timed out after {timeout}s"
            if not ok:
                return {"ok": False, "reason": "tests_fail", "log_tail": text[-LOG_TAIL:]}
        if acceptance_spec and data_dir and not (wt / "tests" / "acceptance" / acceptance_spec["item"]).is_dir():
            return {"ok": False, "reason": "acceptance_missing", "item": acceptance_spec["item"],
                    "log_tail": f"tests/acceptance/{acceptance_spec['item']}/ is missing in the merged tree"}
        warnings = list((mobile_spec or {}).get("warnings") or [])
        if mobile_spec and mobile_spec.get("config"):
            m = mobilecheck.run_project(mobile_spec, wt, timeout=timeout)
            if m["status"] == "fail":
                return {"ok": False, "reason": "mobile_fail", "findings": m["findings"], "message": m["message"],
                        "start_failed": bool(m.get("start_failed")), "log_tail": ""}
            if m["status"] == "skipped":
                warnings.append(m["message"])
        extra = {"warnings": warnings} if warnings else {}
        if acceptance_spec and data_dir:
            a = acceptance.run(project, acceptance_spec, wt, data_dir, task_id=task["id"], commit=head(wt),
                               timeout=timeout)
            if not a["ok"]:
                return {"ok": False, "reason": "acceptance_fail", "scenarios": a["scenarios"],
                        "log_tail": a["log_tail"][-LOG_TAIL:], **extra}
            return {"ok": True, "reason": "acceptance_pass", "scenarios": a["scenarios"], "log_tail": text[-LOG_TAIL:],
                    **extra}
        if not project.get("test_command"):
            return {"ok": True, "reason": "merged", **extra}
        return {"ok": True, "reason": "tests_pass", "log_tail": text[-LOG_TAIL:], **extra}
    finally:
        with _repo_lock(repo):
            git("worktree", "remove", "--force", str(wt))


_repo_locks: dict[str, threading.Lock] = {}
_repo_locks_guard = threading.Lock()


def _repo_lock(repo) -> threading.Lock:
    """One lock per repo path, for the git commands that change the repo's worktree list."""
    key = str(Path(repo).resolve())
    with _repo_locks_guard:
        return _repo_locks.setdefault(key, threading.Lock())


def _remove_stale(base: Path, tid: str, max_age_s: float, git) -> None:
    """Delete scratch worktrees of this task left by a crash. A running check is younger than the timeout, so it stays."""
    cutoff = time.time() - max_age_s
    for old in [base / f"_merge-{tid}", *base.glob(f"_merge-{tid}-*")]:
        try:
            if old.is_dir() and old.stat().st_mtime < cutoff:
                git("worktree", "remove", "--force", str(old))
                shutil.rmtree(old, ignore_errors=True)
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


def passing(conn, project: dict, task: dict) -> tuple[bool, str]:
    """True when the latest results pass on the branch's current commit and the eval (if any) passed too."""
    pid = project["id"]
    res = latest(conn, pid, task["id"])
    need = ["tests"] + (["eval"] if eval_command_for(conn, pid, task) else [])
    cur = head(task["worktree_path"]) if task.get("worktree_path") else None
    for kind in need:
        r = res.get(kind)
        if not r:
            return False, f"no {kind} result yet"
        if r["outcome"] != "pass":
            return False, f"the latest {kind} run did not pass"
        if cur and r["commit_sha"] != cur:
            return False, f"the {kind} result is for an older commit; run it again"
    return True, ""
