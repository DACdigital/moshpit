"""One uv cache per task, shared by the task's runs (builder and reviewer work in one worktree; if the reviewer gets
its own clean worktree one day, it gets its own cache too). The CLI sandbox lets a run reach its own task's cache
only. moshpit's own project commands never get it. A run holds a shared lock on its cache; only a cache that nobody
holds is removed.

Servers of one user share the folder of the caches. A server whose database is elsewhere than in that folder's default
puts a tag of its data folder into its cache names, and each server removes only names of its own kind."""

import contextlib
import fcntl
import hashlib
import logging
import os
import re
from collections.abc import Collection
from pathlib import Path

from moshpit.runs import scratch

log = logging.getLogger(__name__)
PREFIX = "task-"
TASK_CAP = 5 << 30
TOTAL_CAP = 10 << 30
_TAGGED = re.compile(PREFIX + "[0-9a-f]{6}-[0-9a-f]{16}")


def root(data_dir: Path | str) -> Path:
    return scratch.beside(data_dir, "uv-cache")


def server_tag(data_dir: Path | str, run_dir: Path | str) -> str:
    """Empty for the server whose data folder is `run_dir` (the default), else 6 hex of the resolved data folder."""
    own = Path(data_dir).resolve()
    return "" if own == Path(run_dir).resolve() else hashlib.sha256(os.fsencode(own)).hexdigest()[:6]


def _owns(n: str, tag: str) -> bool:
    """A cache of the server `tag`. The default server's are all names that carry no tag."""
    if tag:
        return bool(_TAGGED.fullmatch(n)) and n.startswith(f"{PREFIX}{tag}-")
    return not _TAGGED.fullmatch(n)


def name(project_id: str, task_id: str, tag: str = "") -> str:
    return PREFIX + (f"{tag}-" if tag else "") + hashlib.sha256(f"{project_id}\0{task_id}".encode()).hexdigest()[:16]


def open_task(data_dir: Path | str, project_id: str, task_id: str, tag: str = "") -> tuple[Path, int]:
    """The task's cache folder, made if missing and marked as just used, and the fd of this run's lock on it."""
    p = scratch.private_root(data_dir, "uv-cache") / name(project_id, task_id, tag)
    with scratch.making("uv-cache"), contextlib.suppress(FileExistsError):
        os.mkdir(p, 0o700)
    fd = scratch.take(p, fcntl.LOCK_SH) if scratch.own_dir(p) else None
    if fd is None:
        raise RuntimeError("the uv cache of this task is not a folder of this user, or it is being removed")
    os.utime(fd)
    return p, fd


def size(path: Path | str) -> int:
    """Bytes on disk under `path`; links are not followed and a hard-linked file counts once."""
    total, seen, todo = 0, set(), [os.fspath(path)]
    while todo:
        try:
            with os.scandir(todo.pop()) as entries:
                for e in entries:
                    st = e.stat(follow_symlinks=False)
                    if (st.st_dev, st.st_ino) not in seen:
                        seen.add((st.st_dev, st.st_ino))
                        total += st.st_blocks * 512
                    if e.is_dir(follow_symlinks=False):
                        todo.append(e.path)
        except OSError as ex:
            log.warning("part of a uv cache cannot be measured: %s", type(ex).__name__)
    return total


def _drop(r: Path, n: str) -> bool:
    """Remove the cache `n` if no run holds it."""
    fd = scratch.take(r / n)
    if fd is None:
        return False
    try:
        scratch.remove_in(r, r / n, PREFIX)
    finally:
        os.close(fd)
    return True


def prune(data_dir: Path | str, *, keep: Collection[str], task_cap: int = TASK_CAP,
          total_cap: int = TOTAL_CAP, tag: str = "") -> None:
    """Remove the caches of tasks not in `keep`, then what is over a cap, the least recently used first. A cache that
    a live run holds is never removed."""
    r = root(data_dir)
    sizes: dict[str, int] = {}
    used: dict[str, float] = {}
    for n in (n for n in scratch.names_in(r, PREFIX) if _owns(n, tag)):
        if n not in keep and _drop(r, n):
            continue
        if st := scratch.own_dir(r / n):
            sizes[n], used[n] = size(r / n), st.st_mtime
    total = sum(sizes.values())
    for n in sorted(sizes, key=used.__getitem__):
        if (sizes[n] > task_cap or total > total_cap) and _drop(r, n):
            total -= sizes[n]
