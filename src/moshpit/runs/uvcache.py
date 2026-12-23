"""One uv cache per task, shared by the task's runs (builder and reviewer work in one worktree; if the reviewer gets
its own clean worktree one day, it gets its own cache too). The CLI sandbox lets a run reach its own task's cache
only. moshpit's own project commands never get it."""

import contextlib
import hashlib
import logging
import os
from collections.abc import Collection
from pathlib import Path

from moshpit.runs import scratch

log = logging.getLogger(__name__)
PREFIX = "task-"
TASK_CAP = 5 << 30
TOTAL_CAP = 10 << 30


def root(data_dir: Path | str) -> Path:
    return scratch.beside(data_dir, "uv-cache")


def name(project_id: str, task_id: str) -> str:
    return PREFIX + hashlib.sha256(f"{project_id}\0{task_id}".encode()).hexdigest()[:16]


def open_task(data_dir: Path | str, project_id: str, task_id: str) -> Path:
    """The task's cache folder, made if missing and marked as just used."""
    p = scratch.private_root(root(data_dir)) / name(project_id, task_id)
    with contextlib.suppress(FileExistsError):
        os.mkdir(p, 0o700)
    if scratch.own_dir(p) is None:
        raise RuntimeError("the uv cache of this task is not a folder of this user")
    os.utime(p, follow_symlinks=False)
    return p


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


def prune(data_dir: Path | str, *, keep: Collection[str], busy: Collection[str], task_cap: int = TASK_CAP,
          total_cap: int = TOTAL_CAP) -> None:
    """Remove the caches of tasks not in `keep`, then what is over a cap, the least recently used first. A cache in
    `busy` (a live run uses it) is never removed."""
    r = root(data_dir)
    sizes: dict[str, int] = {}
    used: dict[str, float] = {}
    for n in scratch.names_in(r, PREFIX):
        if n not in keep and n not in busy:
            scratch.remove_in(r, r / n, PREFIX)
        elif st := scratch.own_dir(r / n):
            sizes[n], used[n] = size(r / n), st.st_mtime
    total = sum(sizes.values())
    for n in sorted(sizes, key=used.__getitem__):
        if n not in busy and (sizes[n] > task_cap or total > total_cap):
            scratch.remove_in(r, r / n, PREFIX)
            total -= sizes[n]
