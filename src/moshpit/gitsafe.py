"""moshpit's own git calls on a project repo or one of its task worktrees.

An agent can change files in its worktree, and a git config or hook there would run a program on the host the next time
moshpit calls git. So these calls name the git dir themselves (GIT_DIR, GIT_COMMON_DIR: taken from the main repo's
registry of worktrees, never from the worktree's own `.git` file or `commondir`) and turn off fsmonitor and hooks.
"""

import subprocess
from pathlib import Path

from moshpit.privacy import git_env
from moshpit.safe_read import read_text_safe

NO_PROGRAMS = ["-c", "core.fsmonitor=", "-c", "core.hooksPath=/dev/null"]


def pinned(repo: Path | str, cwd: Path | str | None = None) -> tuple[list[str], dict[str, str]]:
    """(leading git args, env) for a git call in `cwd` (the main repo `repo` when None, else one of its worktrees).
    Raises ValueError for a directory the repo does not list as one of its worktrees."""
    repo = Path(repo).resolve()
    common = repo / ".git"
    if not common.is_dir():
        raise ValueError(f"{repo} is not the main checkout of a repo")
    here = repo if cwd is None else Path(cwd).resolve()
    gitdir: Path | None = common
    if here != repo:
        gitdir = None
        for d in sorted((common / "worktrees").glob("*")):
            try:
                recorded = read_text_safe(d / "gitdir", max_bytes=4096).strip()
            except (OSError, ValueError):
                continue
            if Path(recorded).parent.resolve() == here:
                gitdir = d
                break
        if gitdir is None:
            raise ValueError(f"{here} is not a worktree of {repo}")
    env = git_env()
    env.update(GIT_DIR=str(gitdir), GIT_COMMON_DIR=str(common))
    return list(NO_PROGRAMS), env


def branch_sha(repo: Path | str, branch: str) -> str:
    """The commit `refs/heads/<branch>` of the main repo `repo` points at, as a full id, through a pinned call (never
    a git started in an agent's worktree). Raises GateError 409 for a bad name, a missing branch or a non-commit."""
    from moshpit.gates.errors import GateError
    if not branch or branch.startswith("-"):
        raise GateError(409, "GIT_FAILED", f"'{branch[:60]}' is not a branch name")
    r = run(repo, "show-ref", "--verify", "--hash", f"refs/heads/{branch}")
    sha = r.stdout.strip()
    if r.returncode != 0 or not sha:
        raise GateError(409, "GIT_FAILED", f"git show-ref failed: {(r.stderr or r.stdout).strip()}")
    if run(repo, "rev-parse", "--verify", f"{sha}^{{commit}}").stdout.strip() != sha:
        raise GateError(409, "GIT_FAILED", f"'{branch[:60]}' does not point at a commit")
    return sha


def run(repo: Path | str, *args: str, cwd: Path | str | None = None, text: bool = True,
        check: bool = False) -> subprocess.CompletedProcess:
    """`git <args>` in `cwd` (default: the repo), pinned as above. Output is captured."""
    pre, env = pinned(repo, cwd)
    return subprocess.run(["git", "-C", str(cwd or repo), *pre, *args], capture_output=True, text=text, env=env,
                          check=check)
