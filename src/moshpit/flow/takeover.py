"""Takes the commits of a task that has its own git folder into the project repo. Nothing calls it yet.
The task folder is not trusted: its `task/<id>` is a claim, read and sent from inside the project-command sandbox. The
project repo checks every object. Host git never runs in the folder.

A commit that does not contain the project's `task/<id>` is a rewrite: the task's merge gate is withdrawn first, and
the old tip stays under `refs/moshpit/replaced/<id>/` until `drop_replaced`, which is for the task's merge or cancel.
"""

import re
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from moshpit import audit, db, gitsafe, mirror, mirror_import
from moshpit.flow.gitio import REPO_LOCK, git
from moshpit.gates import approvals
from moshpit.safe_read import FileMissing, ReadError, unlink_under

MESSAGES = {
    "agent_repo": "the task folder or the project repo is not one that moshpit can read",
    "no_sandbox": "there is no sandbox here, so the task folder cannot be read",
    "bad_task_id": "the task id cannot name a branch",
    "no_task_branch": "no commit could be read on the task branch of the task folder",
    "too_large": "the task's history is larger than the import limit",
    "import_failed": "the task's commits could not be taken into the project repo",
    "no_common_history": "the task branch shares no history with main",
    "lfs_missing": "the task branch needs large files (LFS) that the project repo does not have",
}
_NONE = "0" * 40  # the old value of a ref that must not exist yet
_ONE = threading.Lock()  # one take-over at a time: two would share an incoming ref. Taken before REPO_LOCK.
_POINTER = re.compile(rb"version https://git-lfs\.github\.com/spec/v1\n(?:ext-[^\n]*\n)*"
                      rb"oid sha256:([0-9a-f]{64})\nsize [0-9]+\n")


class TakeoverRefused(Exception):
    """A take-over that did not happen. `category` is a key of MESSAGES; the text holds no path and no git output."""

    def __init__(self, category: str):
        super().__init__(MESSAGES[category])
        self.category = category


def _value(repo: Path | str, ref: str) -> str:
    return git(repo, "show-ref", "--verify", "--hash", ref, check=False).stdout.strip()  # this ref, never a tag


def _ancestry(repo: Path | str, *args: str) -> bool:
    code = git(repo, "merge-base", *args, check=False).returncode
    if code not in (0, 1):
        raise TakeoverRefused("import_failed")
    return code == 0


def _check_lfs(repo: Path | str, main: str, sha: str) -> None:
    """Refuse when a commit that `sha` adds to `main` holds an LFS pointer whose file the project does not have."""
    log = gitsafe.run(repo, "log", "--format=", "--raw", "--no-abbrev", "--no-renames", "--text", "--no-textconv",
                      "--no-ext-diff", "--diff-merges=dense-combined", "-G^oid sha256:", f"{main}..{sha}", text=False)
    if log.returncode != 0:
        raise TakeoverRefused("import_failed")
    for line in log.stdout.splitlines():
        colons = len(line) - len(line.lstrip(b":"))
        if not colons:
            continue
        blob = line[colons:].split()[2 * colons + 1].decode()  # the result's id: after the modes and the parents' ids
        if blob == _NONE or int(gitsafe.run(repo, "cat-file", "-s", blob, check=True).stdout) > 1024:
            continue
        found = _POINTER.fullmatch(gitsafe.run(repo, "cat-file", "blob", blob, text=False, check=True).stdout)
        if found:
            oid = found[1].decode()
            if not (Path(repo) / ".git" / "lfs" / "objects" / oid[:2] / oid[2:4] / oid).is_file():
                raise TakeoverRefused("lfs_missing")


def _fetch(project: Path | str, folder: Path, task_id: str, sha: str, incoming: str, data_dir: Path | str,
           timeout: float) -> None:
    with mirror_import._clone_refusals():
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


def _move(conn: sqlite3.Connection, bus: Any, pid: str, task_id: str, repo: Path | str, sha: str, old: str) -> None:
    """Inside `_locked`: no merge runs between the withdrawn gate and the moved branch."""
    rewritten = bool(old) and not _ancestry(repo, "--is-ancestor", old, sha)
    if rewritten:
        closed = approvals.withdraw_merge_gates(conn, pid, task_id, note="the task branch was rewritten")
        conn.commit()
        for a in closed:
            approvals.publish(bus, "decided", a)
        if git(repo, "update-ref", f"refs/moshpit/replaced/{task_id}/{old}", old, check=False).returncode != 0:
            raise TakeoverRefused("import_failed")
    # --no-deref: a ref that names another ref is replaced, and the other one stays
    ref = f"refs/heads/task/{task_id}"
    if git(repo, "update-ref", "--no-deref", ref, sha, old or _NONE, check=False).returncode != 0:
        raise TakeoverRefused("import_failed")
    audit.record(conn, pid, "took over task branch", "task", task_id, {"commit": sha, "rewritten": rewritten},
                 actor_type="moshpit", actor_id="moshpit")


def take_over(conn: sqlite3.Connection, bus: Any, project: dict, task_id: str, folder: Path | str, *,
              data_dir: Path | str, timeout: float = mirror_import.TIMEOUT_S) -> str:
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
            with mirror_import._clone_refusals():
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
                _check_lfs(repo, main, sha)
                with _locked(conn):
                    _move(conn, bus, pid, task_id, repo, sha, _value(repo, ref))
            finally:
                drop()
        except TakeoverRefused:
            raise
        except mirror.MirrorUnavailable as e:  # how the reads of the task folder refuse
            raise TakeoverRefused(e.category if e.category in MESSAGES else "import_failed") from None
        except ReadError:  # the lock's folder is a link
            raise TakeoverRefused("import_failed") from None
        except gitsafe.RunnerError:  # a time or output limit, or an old git
            raise TakeoverRefused("import_failed") from None
    return sha


def drop_replaced(repo: Path | str, task_id: str) -> None:
    """Delete the kept old tips of a task, for its merge or cancel."""
    with REPO_LOCK:
        for name in git(repo, "for-each-ref", "--format=%(refname)", f"refs/moshpit/replaced/{task_id}/").stdout.split():
            git(repo, "update-ref", "-d", name)
