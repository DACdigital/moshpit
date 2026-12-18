"""Guarded git push after a successful merge. A push problem never undoes the merge.

Guards: the `origin` URL must equal the configured remote, the branch must be on the allow list, and the
argv never has a force flag or a "+" refspec. moshpit never reads the ssh key; it only gives its path to ssh."""

import os
import shlex
import sqlite3
import subprocess
from pathlib import Path

from moshpit import audit, db
from moshpit.flow.gitio import REPO_LOCK
from moshpit.integrations import config
from moshpit.privacy import scrub_paths

TIMEOUT_S = 120


class PushRefused(Exception):
    pass


def build_argv(branch: str) -> list[str]:
    """The one place that builds the push command (after `git -C <repo>`)."""
    ref = f"refs/heads/{branch}"
    argv = ["push", "origin", f"{ref}:{ref}"]
    for a in argv:
        if a in ("-f", "--force") or a.startswith("--force") or a.startswith("+") or ":+" in a:
            raise PushRefused(f"forbidden push argument: {a}")
    return argv


def branch_allowed(entries, branch: str) -> bool:
    """The one allow-list check. An entry is an exact branch name, or a pattern ending in "/*" that matches
    one more path segment (`task/*` matches `task/T-1`, not `task/a/b`). Any other wildcard is a ConfigError."""
    if not isinstance(entries, (list, tuple)):
        raise config.ConfigError("push.branches must be a list of branch names")
    allowed = False
    for e in entries:
        if not isinstance(e, str) or not e or e.startswith("/") or any(c in e[:-2 if e.endswith("/*") else None] for c in "*?["):
            raise config.ConfigError(f"push.branches entry {e!r}: use an exact branch name or a pattern ending in '/*'")
        if e.endswith("/*"):
            rest = branch[len(e) - 1:] if branch.startswith(e[:-1]) else ""
            allowed = allowed or bool(rest) and "/" not in rest
        else:
            allowed = allowed or e == branch
    return allowed


def _git(repo, *args, env=None):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env, timeout=TIMEOUT_S)


def _url_problem(repo, remote) -> str | None:
    url = _git(repo, "remote", "get-url", "--push", "--all", "origin")
    urls = [u.strip() for u in url.stdout.splitlines() if u.strip()] if url.returncode == 0 else []
    if not urls or any(u != remote for u in urls):
        return f"origin pushes to '{', '.join(urls) or 'not set'}', not the configured remote"
    return None


def _env(cfg) -> dict:
    """The non-interactive env: git never prompts, ssh uses only the configured key."""
    key = str(Path(str(cfg["key"])).expanduser())
    return {**os.environ, "GIT_SSH_COMMAND": f"ssh -i {shlex.quote(key)} -o IdentitiesOnly=yes", "GIT_TERMINAL_PROMPT": "0"}


def push_after_merge(conn: sqlite3.Connection, bus, project: dict, merge_commit: str, *, actor_type: str,
                     actor_id: str) -> dict:
    """Push the project's main branch if integrations.yaml allows it. Never raises. Returns {outcome, ...}."""
    pid, repo, branch = project["id"], project["repo_path"], project["main_branch"]
    try:
        cfg = config.section(config.data_dir_of(conn), pid, "push")
        if not cfg:
            return {"outcome": "off"}
        return _push(conn, bus, pid, repo, branch, merge_commit, cfg, actor_type, actor_id)
    except Exception as e:  # the merge is done; report, do not raise
        return _report(conn, bus, pid, "push failed", {"error": f"{type(e).__name__}: {e}", "ref": branch},
                       actor_type, actor_id)


def _report(conn, bus, pid, action, detail, actor_type, actor_id) -> dict:
    """The human notice: an audit entry plus a bus event of kind "push" (the UI shows it)."""
    audit.record(conn, pid, action, "push", detail.get("ref", "-"), detail, actor_type=actor_type, actor_id=actor_id)
    conn.commit()
    outcome = {"pushed": "pushed", "push refused": "refused", "push failed": "failed"}[action]
    if bus:
        bus.publish({"project_id": pid, "run_id": None, "kind": "push", "outcome": outcome, **detail})
    return {"outcome": outcome, **detail}


def _push(conn, bus, pid, repo, branch, merge_commit, cfg, actor_type, actor_id) -> dict:
    remote = str(cfg.get("remote") or "")
    ref = f"refs/heads/{branch}"
    base = {"remote": remote, "ref": ref}

    def refuse(reason):
        return _report(conn, bus, pid, "push refused", {**base, "reason": reason}, actor_type, actor_id)

    allowed = cfg.get("branches") or []
    if not remote or not cfg.get("key"):
        return refuse("push config needs remote and key")
    if not branch_allowed(allowed, branch):
        return refuse(f"branch '{branch}' is not in the allow list")
    # The push URLs after pushurl and insteadOf rewrites: every one must be the configured remote.
    bad = _url_problem(repo, remote)
    if bad:
        return refuse(bad)
    try:
        argv = build_argv(branch)
    except PushRefused as e:
        return refuse(str(e))
    old = _git(repo, "rev-parse", "--verify", f"refs/remotes/origin/{branch}")
    old_sha = old.stdout.strip() if old.returncode == 0 else "none"
    env = _env(cfg)
    # Repo hooks never run here: this process is not sandboxed and its env names the deploy key.
    r = _git(repo, "-c", "core.hooksPath=/dev/null", *argv, env=env)
    detail = {**base, "old": old_sha, "new": merge_commit, "range": f"{old_sha[:8]}..{merge_commit[:8]}"}
    if r.returncode != 0:
        # No retry, no force: a rejected push (for example not a fast-forward) waits for a human.
        return _report(conn, bus, pid, "push failed", {**detail, "output": (r.stderr or r.stdout).strip()[-500:]},
                       actor_type, actor_id)
    return _report(conn, bus, pid, "pushed", detail, actor_type, actor_id)


def delete_remote_branch(conn: sqlite3.Connection, project: dict, branch: str, *, actor_type: str,
                         actor_id: str) -> dict:
    """Delete a merged task branch on the remote, through the same guards as the push. Never raises.
    Returns {outcome: "deleted" | "absent" | "failed" | "refused" | "off", ...}. A missing remote branch is not an error."""
    pid, repo = project["id"], project["repo_path"]
    detail = {"branch": branch}
    try:
        cfg = config.section(config.data_dir_of(conn), pid, "push")
        if not cfg:
            return {"outcome": "off"}
        remote = str(cfg.get("remote") or "")
        detail["remote"] = remote
        problem = None
        if not remote or not cfg.get("key"):
            problem = "push config needs remote and key"
        elif (not branch.startswith("task/") or branch == project["main_branch"]
              or branch in [e for e in (cfg.get("branches") or []) if not str(e).endswith("/*")]):
            problem = f"'{branch}' is a protected branch"
        else:
            problem = _url_problem(repo, remote)
        if problem:
            outcome, action, detail = "refused", "remote branch delete refused", {**detail, "reason": problem}
        else:
            r = _git(repo, "-c", "core.hooksPath=/dev/null", "push", "origin", "--delete", f"refs/heads/{branch}",
                     env={**_env(cfg), "LC_ALL": "C"})  # LC_ALL: the "does not exist" check reads English
            err = (r.stderr or r.stdout).strip()
            if r.returncode == 0:
                outcome, action = "deleted", "remote branch deleted"
            elif "remote ref does not exist" in err:
                outcome, action = "absent", "remote branch already gone"
            else:
                outcome, action, detail = "failed", "remote branch delete failed", {**detail, "output": err[-500:]}
    except Exception as e:  # incl. the timeout; the merge is done
        outcome, action, detail = "failed", "remote branch delete failed", {**detail, "error": f"{type(e).__name__}: {e}"}
    audit.record(conn, pid, action, "branch", branch, detail, actor_type=actor_type, actor_id=actor_id)
    conn.commit()
    return {"outcome": outcome, **detail}


def _task_push(project: dict, cfg: dict | None, branch: str) -> tuple[str, str]:
    """The guarded push of one task branch, no database. Returns (outcome, reason)."""
    repo = project["repo_path"]
    remote = str(cfg.get("remote") or "") if cfg else ""
    if not cfg or not remote or not cfg.get("key"):
        return "refused", "push config needs remote and key"
    try:
        allowed = branch_allowed(cfg.get("branches") or [], branch)
    except config.ConfigError as e:
        return "refused", f"push.branches is invalid: {e}"
    if not allowed:
        return "refused", "branch not allowed by the push allow list"
    bad = _url_problem(repo, remote)
    if bad:
        return "refused", bad
    ref = f"refs/heads/{branch}"
    local = _git(repo, "rev-parse", "--verify", ref)
    if local.returncode != 0:
        return "failed", f"local branch '{branch}' not found"
    tracked = _git(repo, "rev-parse", "--verify", f"refs/remotes/origin/{branch}")
    if tracked.returncode == 0:
        if tracked.stdout.strip() == local.stdout.strip():
            return "skipped", "no new commits"
        if _git(repo, "merge-base", "--is-ancestor", tracked.stdout.strip(), ref).returncode != 0:
            return "refused", "not a fast-forward of the remote branch; moshpit never forces a push"
    argv = build_argv(branch)
    r = _git(repo, "-c", "core.hooksPath=/dev/null", *argv, env={**_env(cfg), "LC_ALL": "C"})
    if r.returncode == 0:
        return "ok", ""
    err = (r.stderr or r.stdout).strip()
    if "non-fast-forward" in err or "fetch first" in err or "[rejected]" in err:
        return "refused", "not a fast-forward of the remote branch; moshpit never forces a push"
    return "failed", err[-300:]


def push_task_branch(conn: sqlite3.Connection, project: dict, task_id: str) -> dict:
    """Push local `task/<task_id>` with the guards of the main push, fast-forward only. Never raises.
    Writes one `forge push` audit row. Returns {ok, outcome, reason}; outcome is ok, skipped, failed or refused."""
    branch = f"task/{task_id}"
    try:
        cfg = config.section(config.data_dir_of(conn), project["id"], "push")
        with REPO_LOCK:  # git only; no database lock is held across the network call
            outcome, reason = _task_push(project, cfg, branch)
    except Exception as e:  # incl. the timeout and an unreadable integrations.yaml
        outcome, reason = "failed", f"{type(e).__name__}: {e}"
    reason = scrub_paths(reason)
    try:
        db.begin_write(conn)
        audit.record(conn, project["id"], "forge push", "task", task_id,
                     {"task": task_id, "step": "push", "outcome": outcome, "reason": reason},
                     actor_type="moshpit", actor_id="moshpit")
        conn.commit()
    except Exception as e:
        conn.rollback()
        outcome, reason = "failed", scrub_paths(f"audit write failed: {type(e).__name__}")
    return {"ok": outcome in ("ok", "skipped"), "outcome": outcome, "reason": reason}
