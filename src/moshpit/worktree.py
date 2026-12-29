"""Git worktree manager: one worktree per task, branch task/<T-id>."""

import contextlib
import logging
import os
import re
import stat
import threading
from dataclasses import dataclass
from collections.abc import Sequence
from pathlib import Path

from moshpit import branchname, gitsafe, sandbox
from moshpit.privacy import git_identity_args
from moshpit.safe_read import (FileMissing, NotARegularFile, ReadError, make_dirs_under, read_text_safe,
                               rename_under, rmtree_under, write_bytes_under)

SETUP_TIMEOUT_S = 900
LFS_TIMEOUT_S = 900
log = logging.getLogger(__name__)


class WorktreeError(Exception):
    pass


class SetupFailed(WorktreeError):
    """The setup command did not run to a good end. `said` is one line without its output, `output` is what it
    printed."""

    def __init__(self, returncode: int | None, output: str, said: str | None = None):
        self.said = said or f"setup command failed ({returncode}; {sandbox.SETUP_LIMITS})"
        self.output = output
        super().__init__(self.said if said else f"{self.said}: {output}")


def _check_task_id(task_id: str) -> None:
    """A task id goes into ref names and a folder name."""
    if not re.fullmatch(branchname.SEG, task_id):
        raise WorktreeError("the task id is not one plain name")


@dataclass
class Worktree:
    path: Path
    branch: str | None
    head: str
    lfs_missing: tuple[str, ...] = ()  # files left as LFS pointers: the project does not have their content


_review_locks: dict[tuple[str, str], threading.Lock] = {}


def review_key(task_id: str) -> str:
    """The name of the reviewer's folder and of its refs. A task id has no dot, so it is no task's own."""
    return f"{task_id}.review"


def _git(repo: Path, *args: str, cwd: Path | None = None, input: str | None = None) -> str:
    """git in the repo, or in its worktree `cwd`: pinned to the repo's own git dirs, with fsmonitor and hooks off."""
    r = gitsafe.run(repo, *args, cwd=cwd, input=input)
    if r.returncode != 0:
        raise WorktreeError(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


DEFAULT_WORKTREE_DIR = ".worktrees"
# A task's git dir is built here, inside the project's `.git`, and moved into the task folder when it is complete.
_BUILD_DIR = (".git", "moshpit", "new")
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

    def is_own(self, task_id: str) -> bool:
        """True when the task's folder has its own git dir (`create_own`): the project does not list the folder as a
        worktree and keeps a base ref for it. Both are read from the project, never from the folder. A link in the
        folder's place is no listed worktree, also when it leads to one."""
        path = self.path_for(task_id)
        if not path.is_symlink():
            try:
                gitsafe.registered_gitdir(self.repo, path)
                return False
            except ValueError:
                pass
        return gitsafe.run(self.repo, "show-ref", "--verify", "--quiet", f"refs/moshpit/base/{task_id}").returncode == 0

    def create(self, task_id: str) -> Worktree:
        path = self._new_path(task_id)
        if self.setup and (refused := sandbox.setup_refusal()):  # known now: nothing written
            raise WorktreeError(f"setup command did not run: {refused}")
        branch, start = self._new_start(task_id)
        _git(self.repo, "worktree", "add", "-b", branch, str(path), start)
        try:
            self.run_setup(path)
        except BaseException as e:  # else the next try finds the folder and never gets to setup
            try:
                self.remove(task_id, force=True, delete_branch=True)
            except WorktreeError:
                if isinstance(e, WorktreeError):  # moshpit's own message: say what is left behind
                    raise WorktreeError(f"{e}\nand the task folder and its branch {branch} could not be removed") from e
                raise e
            raise
        return Worktree(path, branch, _git(self.repo, "rev-parse", "HEAD", cwd=path))

    def _new_path(self, task_id: str) -> Path:
        if self.dir_error:
            raise WorktreeError(self.dir_error)
        path = self.path_for(task_id)
        if path.exists():
            raise WorktreeError(f"worktree already exists: {path}")
        return path

    def _new_start(self, task_id: str) -> tuple[str, str]:
        """(branch, commit of the main branch) for a new task folder; the folder it goes in is made and excluded."""
        self._exclude_root()
        try:  # no link below the repo is followed
            make_dirs_under(self.repo, self.root.relative_to(self.repo).parts)
        except ReadError as e:
            raise WorktreeError(f"could not make the worktree folder: {e}") from None
        if not self.main_branch or self.main_branch.startswith("-"):
            raise WorktreeError(f"'{self.main_branch[:60]}' is not a branch name")
        # By commit id: a tag named like the main branch would win over the branch if the bare name were used.
        start = _git(self.repo, "show-ref", "--verify", "--hash", f"refs/heads/{self.main_branch}")
        if _git(self.repo, "rev-parse", "--verify", f"{start}^{{commit}}") != start:
            raise WorktreeError(f"'{self.main_branch[:60]}' does not point at a commit")
        return self.branch_for(task_id), start

    # ---- a task folder with its own `.git`, which borrows the project's objects. No flow uses it yet.

    def review_folder(self, task_id: str) -> Path:
        """The folder the reviewer of a task works in, apart from the builder's: its own `.git`, at the commit of the
        task branch in the project. It is kept while that commit stays (a resumed run) and made again when not. No
        setup command runs in it: the reviewer reads."""
        _check_task_id(task_id)
        key = review_key(task_id)
        path = self.path_for(key)
        with _review_locks.setdefault((str(self.repo), key), threading.Lock()):  # two starts of one review
            head = gitsafe.branch_sha(self.repo, self.branch_for(task_id))
            old = gitsafe.run(self.repo, "rev-parse", "--verify", "--quiet", f"refs/moshpit/base/{key}").stdout.strip()
            # `.git` comes last, with the checkout done: a folder without it is half made
            if old == head and (path / ".git").is_dir() and not path.is_symlink():
                return path
            if old or os.path.lexists(path):
                self.remove_own(key)
            return self.create_own(task_id, review=head).path

    def create_own(self, task_id: str, review: str | None = None) -> Worktree:
        """Make the task folder, and the branch in the project. No setup command runs. moshpit runs git on the folder's
        git dir only before it is in the folder. A failure leaves no folder, branch or ref of this task, or raises an
        error that says something is still there, and keeps the refs it needs.

        With `review`, a commit of the task branch: the reviewer's folder at that commit (`review_folder`). No branch
        is made in the project, and the refs have their own key."""
        _check_task_id(task_id)
        key = review_key(task_id) if review else task_id
        path = self._new_path(key)
        if _git(self.repo, "rev-parse", "--is-shallow-repository") == "true":
            raise WorktreeError("the project repo is a shallow clone: run `git fetch --unshallow` in it first")
        branch, start = self._new_start(task_id)
        ref = f"refs/heads/{branch}"
        if not review:
            if gitsafe.run(self.repo, "symbolic-ref", "--quiet", ref).returncode == 0:
                raise WorktreeError(f"{branch} in the project is a symbolic ref")
            _git(self.repo, "update-ref", "--no-deref", ref, start, "")  # refuses a branch that is there
        made = False
        try:
            if review:  # before the folder: what a stop leaves can then be removed by the next start
                self.set_base(key, start)
            os.mkdir(path)
            made = True
            missing = self._fill_own(path, key, branch, start, review)
            if review:
                self.set_base(key, review)
        except BaseException as e:
            try:
                with contextlib.suppress(FileMissing):
                    rmtree_under(self.repo, _BUILD_DIR, key)
                if made:
                    self._remove_folder(key)
                self._drop_refs(key)
                if not review:
                    _git(self.repo, "update-ref", "--no-deref", "-d", ref, start)  # not when somebody moved it
            except (OSError, ReadError, WorktreeError):
                raise WorktreeError("could not make the task folder, and not all that was made could be removed") from e
            if isinstance(e, (OSError, ReadError)):
                why = e.strerror if isinstance(e, OSError) else e  # no path in the text
                raise WorktreeError(f"could not make the task folder: {why}") from None
            raise
        return Worktree(path, branch, review or start, missing)

    def _fill_own(self, path: Path, task_id: str, branch: str, start: str, head: str | None = None) -> tuple[str, ...]:
        """`start` is the main branch's commit; `head` what `branch` is at, `start` when not given. Returns the files
        that stay LFS pointers (`Worktree.lfs_missing`)."""
        parts = (*_BUILD_DIR, task_id)
        common = gitsafe.registered_gitdir(self.repo)
        build = self.repo.joinpath(*parts)
        git_dir = build / ".git"

        def own(*args: str, work_tree: Path | None = None, input: str | None = None,
                options: tuple[str, ...] = ()) -> None:
            r = gitsafe.run_new(git_dir, *options, *args, work_tree=work_tree, input=input)
            if r.returncode != 0:
                raise WorktreeError(f"git {args[0]} failed in the task folder: {r.stderr.strip()}")

        self.set_base(task_id, start)  # before anything is borrowed
        make_dirs_under(self.repo, _BUILD_DIR)
        rmtree_under(self.repo, _BUILD_DIR, task_id)  # what a crash left
        make_dirs_under(self.repo, parts)
        hashes = "sha256" if len(start) == 64 else "sha1"
        own("init", "--quiet", "--template=", f"--initial-branch={branch}", f"--object-format={hashes}")
        write_bytes_under(build, (".git", "objects", "info"), "alternates", os.fsencode(f"{common / 'objects'}\n"))
        excluded = read_text_safe(common / "info" / "exclude", default="")
        write_bytes_under(build, (".git", "info"), "exclude", excluded.encode())
        name, email = (gitsafe.run(self.repo, "config", "--local", "--get", f"user.{key}").stdout.strip()
                       for key in ("name", "email"))
        neutral = git_identity_args(name, email)  # empty when the project's own identity is neutral
        for pair in neutral[1::2] or (f"user.name={name}", f"user.email={email}"):
            own("config", *pair.split("=", 1))
        given = ("refs/tags", f"refs/remotes/origin/{self.main_branch}")
        shown = _git(self.repo, "for-each-ref", "--format=create %(refname) %(objectname)", *given)
        # What main does not hold needs a ref of its own in the project: a commit off main, and a tag object.
        off_main = set(_git(self.repo, "for-each-ref", f"--no-merged={start}", "--format=%(objectname)", *given).split())
        held = set()  # a set: git refuses a ref that one call names twice
        for entry in _git(self.repo, "for-each-ref", "--format=%(objecttype) %(objectname)", *given).splitlines():
            kind, sha = entry.split()
            if kind != "commit" or sha in off_main:
                held.add(f"update refs/moshpit/kept/{task_id}/{sha} {sha}\n")
        _git(self.repo, "update-ref", "--no-deref", "--stdin", input="".join(sorted(held)))
        mine = [f"create refs/heads/{self.main_branch} {start}", f"create refs/heads/{branch} {head or start}"]
        own("update-ref", "--stdin", input="".join(f"{line}\n" for line in [*mine, *shown.splitlines()]))
        own("reset", "--hard", "--quiet", work_tree=path, options=gitsafe.NO_LFS_FILTER)
        missing = self._fill_lfs(git_dir, path) if gitsafe.lfs_set_up(self.repo) else ()
        # The last step: from here on the git dir can be written by a run, and host git does not run on it.
        rename_under(self.repo, parts, ".git", (*self.root.relative_to(self.repo).parts, task_id))
        rmtree_under(self.repo, _BUILD_DIR, task_id)
        return missing

    def _fill_lfs(self, git_dir: Path, path: Path) -> tuple[str, ...]:
        """Give the folder the project's git-lfs entries and put the content of the LFS files in place, from the
        project's LFS objects only. A file whose object is not there stays a pointer and is named."""
        for key, value in gitsafe.LFS_ENTRIES:
            r = gitsafe.run_new(git_dir, "config", f"filter.lfs.{key}", value)
            if r.returncode != 0:
                raise WorktreeError(f"git config failed in the task folder: {r.stderr.strip()}")

        def lfs(*args: str) -> str:
            r = gitsafe.run_lfs(self.repo, git_dir, path, *args, timeout=LFS_TIMEOUT_S)
            if r.limit or r.returncode != 0:
                raise WorktreeError(f"git lfs {args[0]} failed in the task folder: {r.reason or r.stderr.strip()}")
            return r.stdout

        lfs("checkout")
        # One line a file: `<id> * <path>` with content, `<id> - <path>` for a pointer. A line of another shape is the
        # rest of a name that has a line break.
        files: list[list[str]] = []
        for line in lfs("ls-files").removesuffix("\n").split("\n"):
            if found := re.match(r"[0-9a-f]{10} ([*-]) (.*)", line):
                files.append([found[1], found[2]])
            elif files:
                files[-1][1] += f"\n{line}"
        missing = tuple(name for mark, name in files if mark == "-")
        if missing:
            log.warning("LFS files with no object in the project stay pointers: %s", ", ".join(map(repr, missing)))
        return missing

    def set_base(self, task_id: str, commit: str) -> None:
        """Keep in the project what the task folder borrows: `refs/moshpit/base/<id>` names the newest main given to
        the folder, and a main that was rewound keeps the older commit under a ref of its own."""
        _check_task_id(task_id)
        base = f"refs/moshpit/base/{task_id}"
        old = gitsafe.run(self.repo, "rev-parse", "--verify", "--quiet", base).stdout.strip()
        if old and gitsafe.run(self.repo, "merge-base", "--is-ancestor", old, commit).returncode != 0:
            _git(self.repo, "update-ref", "--no-deref", f"refs/moshpit/kept/{task_id}/{old}", old)
        _git(self.repo, "update-ref", "--no-deref", base, commit)

    def _remove_folder(self, task_id: str) -> None:
        """Remove the task folder, following no link. Raises WorktreeError while something is still there."""
        try:
            rmtree_under(self.repo, self.root.relative_to(self.repo).parts, task_id)
        except FileMissing:
            pass
        except ReadError:  # a link in place of the worktree dir
            raise WorktreeError("could not remove the task folder") from None
        if os.path.lexists(self.path_for(task_id)):
            raise WorktreeError("could not remove the task folder")

    def remove_own(self, task_id: str, delete_branch: bool = False) -> None:
        """Remove a task folder with its own `.git` and all in it, also work that was never committed or taken into
        the project: the caller decides that. A folder is removed only when the project keeps a base ref for it. The
        refs kept for it go only once the folder is gone. The branch is deleted as `git branch -D` does it, which
        refuses one that is checked out."""
        _check_task_id(task_id)
        if self.dir_error:
            raise WorktreeError(self.dir_error)
        path = self.path_for(task_id)
        try:  # read from the project's list of worktrees, never from the folder
            gitsafe.registered_gitdir(self.repo, path)
        except ValueError:
            pass
        else:
            raise WorktreeError("this task folder is a worktree: remove it as one")
        base = f"refs/moshpit/base/{task_id}"
        if os.path.lexists(path) and gitsafe.run(self.repo, "show-ref", "--verify", "--quiet", base).returncode != 0:
            raise WorktreeError("this folder is not a task folder moshpit made: it is left as it is")
        self._remove_folder(task_id)
        self._drop_refs(task_id)
        branch = self.branch_for(task_id)
        exact = f"refs/heads/{branch}"  # show-ref, not for-each-ref: a branch below this name is not this branch
        if delete_branch and gitsafe.run(self.repo, "show-ref", "--verify", "--quiet", exact).returncode == 0:
            _git(self.repo, "branch", "-D", branch)

    def _drop_refs(self, task_id: str) -> None:
        """Delete the refs the project keeps for a task folder: the refs themselves, never what one points to."""
        names = [f"refs/moshpit/base/{task_id}", f"refs/moshpit/kept/{task_id}"]
        found = _git(self.repo, "for-each-ref", "--format=delete %(refname)", *names)
        _git(self.repo, "update-ref", "--no-deref", "--stdin", input=f"{found}\n" if found else "")

    def run_setup(self, path: Path, hide: Sequence[Path | str] = ()) -> None:
        """Run the project's setup command (for example `uv sync`) inside a worktree."""
        if not self.setup:
            return
        r = sandbox.run_project_command(self.setup, kind="setup", cwd=path, repo=self.repo,
                                        hide=hide, timeout=SETUP_TIMEOUT_S, network="user")  # installs need a registry
        if r.limit == "unavailable":
            raise SetupFailed(None, r.output, f"setup command did not run: {r.reason}")
        if r.limit:
            raise SetupFailed(None, r.output, f"setup command stopped: {r.reason}")
        if r.returncode != 0:
            raise SetupFailed(r.returncode, r.stderr.strip() or r.stdout.strip())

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
