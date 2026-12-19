"""Git worktree manager: one worktree per task, branch task/<T-id>."""

import subprocess
from dataclasses import dataclass
from pathlib import Path

from moshpit.privacy import git_env, project_env
from moshpit.safe_read import read_text_safe


class WorktreeError(Exception):
    pass


@dataclass
class Worktree:
    path: Path
    branch: str | None
    head: str


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=git_env())
    if r.returncode != 0:
        raise WorktreeError(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


class WorktreeManager:
    def __init__(self, repo_path: Path | str, worktree_dir: str = ".worktrees",
                 main_branch: str = "main", setup_command: str | None = None):
        self.repo = Path(repo_path).resolve()
        wd = Path(worktree_dir)
        self.root = wd if wd.is_absolute() else self.repo / wd
        self.main_branch = main_branch
        self.setup_command = setup_command

    @staticmethod
    def branch_for(task_id: str) -> str:
        return f"task/{task_id}"

    def path_for(self, task_id: str) -> Path:
        return self.root / task_id

    def create(self, task_id: str) -> Worktree:
        path = self.path_for(task_id)
        if path.exists():
            raise WorktreeError(f"worktree already exists: {path}")
        self._exclude_root()
        self.root.mkdir(parents=True, exist_ok=True)
        branch = self.branch_for(task_id)
        if not self.main_branch or self.main_branch.startswith("-"):
            raise WorktreeError(f"'{self.main_branch[:60]}' is not a branch name")
        # By commit id: a tag named like the main branch would win over the branch if the bare name were used.
        start = _git(self.repo, "show-ref", "--verify", "--hash", f"refs/heads/{self.main_branch}")
        if _git(self.repo, "rev-parse", "--verify", f"{start}^{{commit}}") != start:
            raise WorktreeError(f"'{self.main_branch[:60]}' does not point at a commit")
        _git(self.repo, "worktree", "add", "-b", branch, str(path), start)
        self.run_setup(path)
        return Worktree(path, branch, _git(path, "rev-parse", "HEAD"))

    def run_setup(self, path: Path) -> None:
        """Run the project's setup command (for example `uv sync`) inside a worktree."""
        if not self.setup_command:
            return
        r = subprocess.run(self.setup_command, shell=True, cwd=path, capture_output=True, text=True,
                           env=project_env())
        if r.returncode != 0:
            raise WorktreeError(f"setup command failed ({r.returncode}): {r.stderr.strip() or r.stdout.strip()}")

    def list(self) -> list[Worktree]:
        """Worktrees under the project's worktree dir (the main checkout is not listed)."""
        out = _git(self.repo, "worktree", "list", "--porcelain")
        result = []
        for block in out.split("\n\n"):
            info: dict[str, str] = {}
            for line in block.splitlines():
                key, _, val = line.partition(" ")
                info[key] = val
            if "worktree" not in info:
                continue
            p = Path(info["worktree"]).resolve()
            if self.root.resolve() in p.parents:
                branch = info.get("branch", "").removeprefix("refs/heads/") or None
                result.append(Worktree(p, branch, info.get("HEAD", "")))
        return result

    def remove(self, task_id: str, force: bool = False, delete_branch: bool = False) -> None:
        path = self.path_for(task_id)
        args = ["worktree", "remove", str(path)]
        if force:
            args.append("--force")
        _git(self.repo, *args)
        if delete_branch:
            _git(self.repo, "branch", "-D", self.branch_for(task_id))

    def _exclude_root(self) -> None:
        """Keep the worktree dir out of `git status` without touching tracked files."""
        try:
            rel = self.root.relative_to(self.repo)
        except ValueError:
            return
        exclude = Path(_git(self.repo, "rev-parse", "--git-path", "info/exclude"))
        if not exclude.is_absolute():
            exclude = self.repo / exclude
        exclude.parent.mkdir(parents=True, exist_ok=True)
        line = f"/{rel}/"
        existing = read_text_safe(exclude, default="")
        if line not in existing.splitlines():
            exclude.write_text(existing + ("" if existing.endswith("\n") or not existing else "\n") + line + "\n")
