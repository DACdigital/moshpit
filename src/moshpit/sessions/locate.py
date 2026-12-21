"""Where the session files of a repo live: the encoded store folder of the repo and of each of its worktrees."""

from pathlib import Path

from moshpit import gitsafe


def encode_cwd(path: str) -> str:
    """The store folder name of an absolute path: every `/` and `.` replaced by `-`."""
    return path.replace("/", "-").replace(".", "-")


def repo_cwds(repo: Path) -> list[str]:
    """The repo path plus every worktree path git lists for it, repo first, no duplicates.
    A git failure (not a repo, no git) gives just the repo path."""
    cwds = [str(repo)]
    try:
        r = gitsafe.run(repo, "worktree", "list", "--porcelain")
    except (ValueError, OSError):
        return cwds
    if r.returncode != 0:
        return cwds
    for line in r.stdout.splitlines():
        if line.startswith("worktree "):
            p = line[len("worktree "):]
            if p not in cwds:
                cwds.append(p)
    return cwds