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


def identity_args(repo: Path | str) -> list[str]:
    """Always commit as the repo's own neutral identity, never the global git user (L-69)."""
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
