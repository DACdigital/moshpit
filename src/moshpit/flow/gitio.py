"""Small git helpers for the flow: commit given paths to the project repo, no push."""

import subprocess
import threading
from pathlib import Path

from moshpit.gates.errors import GateError
from moshpit.privacy import git_env, git_identity_args, scrub_paths


# Writes to the project repo (commits, merges) take turns: two git processes on one index would fail.
REPO_LOCK = threading.RLock()


def git(repo: Path | str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=git_env())
    if check and r.returncode != 0:
        raise GateError(409, "GIT_FAILED", f"git {args[0]} failed: {(r.stderr or r.stdout).strip()}")
    return r


def head(repo: Path | str, ref: str = "HEAD") -> str | None:
    r = git(repo, "rev-parse", "--verify", ref, check=False)
    return r.stdout.strip() if r.returncode == 0 else None


def branch_sha(repo: Path | str, branch: str) -> str:
    """The commit a local branch points at, as a full id. A bare name is never handed to git for a gate decision: git
    resolves `main` to refs/tags/main before refs/heads/main, and an agent can create a tag. `show-ref --verify`
    reads exactly `refs/heads/<name>`: the branch or an error. `rev-parse` would also try the tag
    refs/tags/refs/heads/<name> when the branch is gone."""
    if not branch or branch.startswith("-"):
        raise GateError(409, "GIT_FAILED", f"'{branch[:60]}' is not a branch name")
    sha = git(repo, "show-ref", "--verify", "--hash", f"refs/heads/{branch}").stdout.strip()
    # A ref can hold a tag or a tree id: only a commit id is a branch head.
    if git(repo, "rev-parse", "--verify", f"{sha}^{{commit}}", check=False).stdout.strip() != sha:
        raise GateError(409, "GIT_FAILED", f"'{branch[:60]}' does not point at a commit")
    return sha


def identity_args(repo: Path | str) -> list[str]:
    """Always commit as the repo's own neutral identity, never the global git user."""
    def local(key: str) -> str:
        return git(repo, "config", "--local", "--get", key, check=False).stdout.strip()
    return git_identity_args(local("user.name"), local("user.email"))


def commit_paths(repo: Path | str, paths: list[str], message: str) -> str | None:
    """Stage and commit only `paths` (relative to the repo). Returns the commit id, or None if nothing changed."""
    with REPO_LOCK:
        git(repo, "add", "--", *paths)
        if git(repo, "diff", "--cached", "--quiet", "--", *paths, check=False).returncode == 0:
            return None
        git(repo, *identity_args(repo), "commit", "-q", "-m", scrub_paths(message), "--", *paths)
        return head(repo)
