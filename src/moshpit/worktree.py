"""Git worktree manager: one worktree per task, branch task/<T-id>."""

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from moshpit import gitsafe, sandbox
from moshpit.safe_read import NotARegularFile, ReadError, make_dirs_under, read_text_safe, write_bytes_under

SETUP_TIMEOUT_S = 900


class WorktreeError(Exception):
    pass


@dataclass
class Worktree:
    path: Path
    branch: str | None
    head: str


def _git(repo: Path, *args: str, cwd: Path | None = None) -> str:
    """git in the repo, or in its worktree `cwd`: pinned to the repo's own git dirs, with fsmonitor and hooks off."""
    r = gitsafe.run(repo, *args, cwd=cwd)
    if r.returncode != 0:
        raise WorktreeError(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


DEFAULT_WORKTREE_DIR = ".worktrees"
WORKTREE_DIR_REFUSED = "worktree_dir must be a relative path of plain folder names inside the repo"
WORKTREE_DIR_LINK = "worktree_dir has a link or a file in its path"


def check_worktree_dir(repo: Path | str, value: str) -> str | None:
    """None when `value` is a fine worktree folder for `repo`, else a fixed sentence that says why not (no path).
    Fine: relative, every part a plain name (not empty, `.` or `..`, no NUL) and no link or file in the part of the
    path that exists under the repo, so the folder cannot lead out of the repo, for example into the data folder.
    This is a check at one moment. `create` makes the folder with a descriptor walk that follows no link, but
    `git worktree add` takes a path: a folder swapped between the two is not seen."""
    if not isinstance(value, str) or value.startswith("/"):
        return WORKTREE_DIR_REFUSED
    parts = value.split("/")
    if any(p in ("", ".", "..") or "\0" in p for p in parts):
        return WORKTREE_DIR_REFUSED
    here = Path(repo)
    for p in parts:
        here = here / p
        try:
            mode = os.lstat(here).st_mode
        except FileNotFoundError:
            return None  # nothing below this exists yet: the folder will be made as a plain one
        except OSError:
            return WORKTREE_DIR_LINK
        if not stat.S_ISDIR(mode):
            return WORKTREE_DIR_LINK
    return None


class WorktreeManager:
    """`worktree_dir` that `check_worktree_dir` refuses is not used: the manager keeps the default folder for what
    it only reads, and `create` and `remove` raise WorktreeError, so nothing is made or removed at the odd place."""

    def __init__(self, repo_path: Path | str, worktree_dir: str = DEFAULT_WORKTREE_DIR,
                 main_branch: str = "main", setup: list[str] | None = None):
        """`setup` is the accepted setup command (commands.runnable)."""
        self.repo = Path(repo_path).resolve()
        self.dir_error = check_worktree_dir(self.repo, worktree_dir)
        self.root = self.repo / (DEFAULT_WORKTREE_DIR if self.dir_error else worktree_dir)
        self.main_branch = main_branch
        self.setup = setup

    @staticmethod
    def branch_for(task_id: str) -> str:
        return f"task/{task_id}"

    def path_for(self, task_id: str) -> Path:
        return self.root / task_id

    def create(self, task_id: str) -> Worktree:
        if self.dir_error:
            raise WorktreeError(self.dir_error)
        path = self.path_for(task_id)
        if path.exists():
            raise WorktreeError(f"worktree already exists: {path}")
        if self.setup and (refused := sandbox.network_refusal()):  # setup needs a registry: nothing written
            raise WorktreeError(f"setup command did not run: {refused}")
        self._exclude_root()
        try:  # no link below the repo is followed
            make_dirs_under(self.repo, self.root.relative_to(self.repo).parts)
        except ReadError as e:
            raise WorktreeError(f"could not make the worktree folder: {e}") from None
        branch = self.branch_for(task_id)
        if not self.main_branch or self.main_branch.startswith("-"):
            raise WorktreeError(f"'{self.main_branch[:60]}' is not a branch name")
        # By commit id: a tag named like the main branch would win over the branch if the bare name were used.
        start = _git(self.repo, "show-ref", "--verify", "--hash", f"refs/heads/{self.main_branch}")
        if _git(self.repo, "rev-parse", "--verify", f"{start}^{{commit}}") != start:
            raise WorktreeError(f"'{self.main_branch[:60]}' does not point at a commit")
        _git(self.repo, "worktree", "add", "-b", branch, str(path), start)
        self.run_setup(path)
        return Worktree(path, branch, _git(self.repo, "rev-parse", "HEAD", cwd=path))

    def run_setup(self, path: Path) -> None:
        """Run the project's setup command (for example `uv sync`) inside a worktree."""
        if not self.setup:
            return
        r = sandbox.run_project_command(self.setup, kind="setup", cwd=path, repo=self.repo,
                                        timeout=SETUP_TIMEOUT_S, network="user")  # installs need a registry
        if r.limit == "unavailable":
            raise WorktreeError(f"setup command did not run: {r.reason}")
        if r.limit:
            raise WorktreeError(f"setup command stopped: {r.reason}")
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
        if self.dir_error:
            raise WorktreeError(self.dir_error)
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
        line = f"/{rel}/"
        try:
            existing = read_text_safe(exclude, default="")
        except NotARegularFile:  # a link or a FIFO in place of the file
            raise WorktreeError("could not add the worktree folder to .git/info/exclude: not a regular file") from None
        except ReadError as e:  # a folder, or text that is not UTF-8
            raise WorktreeError(f"could not add the worktree folder to .git/info/exclude: {e}") from None
        if line not in existing.splitlines():
            new = existing + ("" if existing.endswith("\n") or not existing else "\n") + line + "\n"
            try:  # from the git folder down, no link is followed
                write_bytes_under(exclude.parent.parent, (exclude.parent.name,), exclude.name, new.encode())
            except (ReadError, OSError) as e:
                why = e.strerror if isinstance(e, OSError) else e  # no path in the text
                raise WorktreeError(f"could not add the worktree folder to .git/info/exclude: {why}") from None
