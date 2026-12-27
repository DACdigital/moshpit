"""Takes the commits of a task that has its own git folder into the project repo.
The task folder is not trusted: its `task/<id>` is a claim, read and sent from inside the project-command sandbox. The
project repo checks every object. Host git never runs in the folder.

A commit that does not contain the project's `task/<id>` is a rewrite: the task's merge gate is withdrawn first, and
the old tip stays under `refs/moshpit/replaced/<id>/` until `drop_replaced`, which is for the task's merge or cancel.
"""

import io
import re
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import IO, Any

from moshpit import audit, db, gitsafe, mirror, mirror_import
from moshpit.flow.gitio import REPO_LOCK, git
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from moshpit.safe_read import FileMissing, ReadError, unlink_under
from moshpit.worktree import WorktreeManager

MESSAGES = {
    "push_keys": "a push key in integrations.yaml cannot be told, so the task folder is not read",
    "agent_repo": "the task folder or the project repo is not one that moshpit can read",
    "no_sandbox": "the task folder cannot be read: moshpit cannot make a sandbox here (the Home page says why)",
    "bad_task_id": "the task id cannot name a branch",
    "no_task_branch": "no commit could be read on the task branch of the task folder",
    "too_large": "the task's history is larger than the import limit",
    "import_failed": "the task's commits could not be taken into the project repo",
    "no_common_history": "the task branch shares no history with main",
    "lfs_missing": "the task branch needs large files (LFS) that the project repo does not have",
    "git_filter": "the task's commits name a git filter that agents cannot run",
}
_NONE = "0" * 40  # the old value of a ref that must not exist yet
_ONE = threading.Lock()  # one take-over at a time: two would share an incoming ref. Taken before REPO_LOCK.
LFS_MAX_OUTPUT = 64_000_000  # bytes of one git call of the LFS check: over it, the take-over is refused
# What git-lfs reads as a pointer, once the text is trimmed and its empty lines are dropped
_POINTER = re.compile(rb"version (?:https://(?:git-lfs|hawser)\.github\.com/spec/v1|http://git-media\.io/v/2)\n"
                      rb"(?:ext-[^\n]*\n)*oid sha256:([0-9a-f]{64})\nsize [0-9]+")


class TakeoverRefused(Exception):
    """A take-over that did not happen. `category` is a key of MESSAGES. `message`, which `why` can spell out, is a text
    of moshpit's own: no git output, and no path of the project or of the person."""

    def __init__(self, category: str, why: str | None = None):
        self.message = why or MESSAGES[category]
        super().__init__(self.message)
        self.category = category


def _value(repo: Path | str, ref: str) -> str:
    return git(repo, "show-ref", "--verify", "--hash", ref, check=False).stdout.strip()  # this ref, never a tag


def _ancestry(repo: Path | str, *args: str) -> bool:
    """`merge-base`: yes or no, and a refusal when git cannot tell. git 2.43 says "no" (1) for a history it cannot
    read, so a "no" counts only when both histories can be walked."""
    code = git(repo, "merge-base", *args, check=False).returncode
    commits = [a for a in args if a != "--is-ancestor"]
    if code != 0 and (code != 1 or git(repo, "rev-list", "--quiet", *commits, check=False).returncode != 0):
        raise TakeoverRefused("import_failed")
    return code == 0


def lfs_pointers(batch: IO[bytes], count: int) -> Iterator[str]:
    """The LFS files that the next `count` entries of a `cat-file --batch` stream point at. Each byte is read once."""
    for _ in range(count):  # "<id> <type> <size>", the bytes, a line break
        data = batch.read(int(batch.readline().split()[2]))
        batch.read(1)
        found = _POINTER.fullmatch(b"\n".join(line for line in data.strip().splitlines() if line))
        if found:
            yield found[1].decode()


def _check_lfs(repo: Path | str, main: str, sha: str, timeout: float, max_output: int) -> None:
    """Refuse when a file that `sha` adds to `main` is an LFS pointer whose file the project does not have. Three git
    calls, however many files there are."""
    def read(*args: str, input: bytes | None = None) -> bytes:
        return gitsafe.run_bounded(repo, *args, input=input, timeout=timeout, max_output=max_output)

    ids = read("rev-list", "--objects", "--no-object-names", sha, "--not", main)
    sizes = (line.split() for line in read("cat-file", "--batch-check", input=ids).splitlines())
    small = [oid for oid, _, size in sizes if int(size) < 1024]  # git-lfs reads no larger file as a pointer
    entries = io.BytesIO(read("cat-file", "--batch", input=b"".join(oid + b"\n" for oid in small)))
    for oid in lfs_pointers(entries, len(small)):
        if not (Path(repo) / ".git" / "lfs" / "objects" / oid[:2] / oid[2:4] / oid).is_file():
            raise TakeoverRefused("lfs_missing")


def _check_filters(repo: Path | str, main_branch: str, incoming: str, branch: str, timeout: float,
                   max_output: int) -> None:
    """The run start's filter check, on the fetched commit: a start cannot see what only a folder's index holds."""
    try:
        gitsafe.check_filters(repo, main_branch, incoming=(incoming, branch), limits=(timeout, max_output))
    except GateError as e:
        raise TakeoverRefused("git_filter", f"the commits were not taken over: {e.message}") from None


def _fetch(project: Path | str, folder: Path, task_id: str, sha: str, incoming: str, data_dir: Path | str,
           timeout: float) -> None:
    with mirror_import._clone_refusals(data_dir):
        r = gitsafe.fetch_import(project, folder, sha, incoming, data_dir=data_dir, timeout=timeout,
                                 into_project=True)
    # git can exit 0 and still leave the ref unset (a shallow folder): it is read back
    if r.returncode != 0 or _value(project, incoming) != sha:
        raise TakeoverRefused("import_failed")


@contextmanager
def _locked(conn: sqlite3.Connection) -> Iterator[None]:
    """The DB write lock, then REPO_LOCK: the order of a merge. Commits, or rolls back on any error. A transaction the
    caller left open is refused by sqlite."""
    db.begin_write(conn)
    try:
        with REPO_LOCK:
            yield
            conn.commit()
    finally:
        if conn.in_transaction:
            conn.rollback()


def _withdraw(conn: sqlite3.Connection, pid: str, task_id: str) -> list[dict]:
    return approvals.withdraw_merge_gates(conn, pid, task_id, note="the task branch was rewritten")


def _audit(conn: sqlite3.Connection, pid: str, task_id: str, detail: dict) -> None:
    audit.record(conn, pid, "task branch taken over", "task", task_id, detail, actor_type="moshpit", actor_id="moshpit")


def _closed(conn: sqlite3.Connection, pid: str, task_id: str) -> bool:
    row = conn.execute("SELECT status FROM task WHERE project_id = ? AND id = ?", (pid, task_id)).fetchone()
    return bool(row) and row[0] in ("done", "cancelled")


def _move(conn: sqlite3.Connection, bus: Any, pid: str, task_id: str, repo: Path | str, sha: str) -> None:
    """Move the project's branch to `sha`. A rewrite takes two steps, each under `_locked`: the merge gates are
    withdrawn and committed first, so a crash never leaves a moved branch with its approval. The branch of a task that
    is merged or cancelled stays, and no old tip is kept for it again."""
    ref = f"refs/heads/task/{task_id}"

    def point(old: str, rewritten: bool) -> None:
        # --no-deref: a ref that names another ref is replaced, and the other one stays
        if git(repo, "update-ref", "--no-deref", ref, sha, old or _NONE, check=False).returncode != 0:
            raise TakeoverRefused("import_failed")
        _audit(conn, pid, task_id, {"outcome": "moved", "sha": sha, "old": old or None, "rewritten": rewritten})

    with _locked(conn):
        if _closed(conn, pid, task_id):
            return
        old = _value(repo, ref)
        if not old or _ancestry(repo, "--is-ancestor", old, sha):
            point(old, False)
            return
        closed = _withdraw(conn, pid, task_id)
    for a in closed:
        approvals.publish(bus, "decided", a)
    with _locked(conn):
        if _closed(conn, pid, task_id):  # cancelled since the first step
            return
        closed = _withdraw(conn, pid, task_id)  # one raised since the first step
        kept = f"refs/moshpit/replaced/{task_id}/{old}"
        if git(repo, "update-ref", "--no-deref", kept, old, check=False).returncode != 0:
            raise TakeoverRefused("import_failed")
        point(old, True)  # refused, and all of this step undone, when the branch is no longer at `old`
    for a in closed:
        approvals.publish(bus, "decided", a)


def take_over(conn: sqlite3.Connection, bus: Any, project: dict, task_id: str, folder: Path | str, *,
              data_dir: Path | str, timeout: float = mirror_import.TIMEOUT_S, max_output: int = LFS_MAX_OUTPUT) -> str:
    """Bring the commit of `task/<task_id>` of the task folder into the project repo, move the project's branch to it
    and return it. Commits what it writes to `conn`, which must have no open transaction; do not hold REPO_LOCK. A
    refusal leaves the branch as it was and raises TakeoverRefused."""
    if not mirror_import._TASK_ID.match(task_id):
        raise TakeoverRefused("bad_task_id")
    pid, repo, folder = project["id"], project["repo_path"], Path(folder)
    ref, incoming = f"refs/heads/task/{task_id}", f"{mirror_import.INCOMING}/{task_id}"
    with _ONE:
        try:
            if folder.is_symlink():  # a link would name another folder to read
                raise TakeoverRefused("agent_repo")
            with mirror_import._clone_refusals(data_dir):
                sha = mirror_import._claimed_head(folder, f"task/{task_id}", data_dir, "no_task_branch", repo)
            if _value(repo, ref) == sha:
                return sha
            gitdir = Path(repo) / ".git"  # a real folder: the read above bound its objects with no link in the path

            def drop() -> None:
                with suppress(FileMissing):  # no folder: no lock was left there by a crash
                    unlink_under(gitdir, ("refs", "moshpit", "incoming"), f"{task_id}.lock")
                git(repo, "update-ref", "--no-deref", "-d", incoming)

            drop()
            try:
                _fetch(repo, folder, task_id, sha, incoming, data_dir, timeout)
                main = gitsafe.branch_sha(repo, project["main_branch"])
                if not _ancestry(repo, main, sha):
                    raise TakeoverRefused("no_common_history")
                _check_lfs(repo, main, sha, timeout, max_output)
                _check_filters(repo, project["main_branch"], incoming, f"task/{task_id}", timeout, max_output)
                _move(conn, bus, pid, task_id, repo, sha)
            finally:
                drop()
        except TakeoverRefused:
            raise
        except mirror.MirrorUnavailable as e:  # how the reads of the task folder refuse
            if e.category == "push_keys":
                raise TakeoverRefused(e.category, e.message) from None
            raise TakeoverRefused(e.category if e.category in MESSAGES else "import_failed") from None
        except ReadError:  # the lock's folder is a link
            raise TakeoverRefused("import_failed") from None
        except gitsafe.RunnerError:  # a time or output limit, or an old git
            raise TakeoverRefused("import_failed") from None
    return sha


def _folders(project: dict) -> WorktreeManager:
    return WorktreeManager(project["repo_path"], project["worktree_dir"], project["main_branch"])


def folder_of(project: dict, task_id: str) -> Path:
    return _folders(project).path_for(task_id)


def has_own_folder(project: dict, task_id: str) -> bool:
    return _folders(project).is_own(task_id)


def bring_up_to_date(conn: sqlite3.Connection, bus: Any, project: dict, task_id: str, *,
                     data_dir: Path | str) -> None:
    """Take over the task's branch before a step that reads it from the project repo. Nothing for a task whose folder
    is a worktree: its branch is there already. `conn` as for `take_over`. A refusal stops the step, as a GateError."""
    try:
        take_over(conn, bus, project, task_id, folder_of(project, task_id), data_dir=data_dir)
    except TakeoverRefused as e:
        _audit(conn, project["id"], task_id,
               {"outcome": "failed" if e.category == "import_failed" else "refused", "category": e.category})
        conn.commit()
        raise GateError(409, "TAKEOVER_REFUSED", f"task {task_id}: {e.message}") from None


def folder_gone(conn: sqlite3.Connection, pid: str, task_id: str) -> None:
    """Record that a step found the task folder gone. Commits."""
    _audit(conn, pid, task_id, {"outcome": "folder gone", "note": "the task folder is gone: commits made there after "
                                "the last take-over may be lost"})
    conn.commit()


def drop_replaced(repo: Path | str, task_id: str) -> None:
    """Delete the kept old tips of a task, for its merge or cancel."""
    with REPO_LOCK:
        for name in git(repo, "for-each-ref", "--format=%(refname)", f"refs/moshpit/replaced/{task_id}/").stdout.split():
            git(repo, "update-ref", "--no-deref", "-d", name)
