"""One scratch folder per run: its TMPDIR. It lives beside the data dir, not in it, because a run may not read the
data dir. moshpit deletes only the `run-*` folders of its own private root, and never follows a link."""

import contextlib
import logging
import os
import shutil
import stat
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)
PREFIX = "run-"


def root(data_dir: Path | str) -> Path:
    d = Path(data_dir).resolve()
    return d.parent / f"{d.name}-scratch"


def _own_dir(p: Path) -> os.stat_result | None:
    """The stat of `p` when it is a real folder (not a link) of this user, else None."""
    try:
        st = p.lstat()
    except OSError:
        return None
    return st if stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() else None


def _private(p: Path) -> bool:
    st = _own_dir(p)
    return st is not None and stat.S_IMODE(st.st_mode) == 0o700


def create(data_dir: Path | str) -> Path:
    r = root(data_dir)
    with contextlib.suppress(FileExistsError):
        os.mkdir(r, 0o700)
    if not _private(r):
        raise RuntimeError("the run scratch folder (<data dir>-scratch) must be a folder of this user with mode 0700, "
                           "not a link")
    return Path(tempfile.mkdtemp(prefix=PREFIX, dir=r))


def _unlock(name: str, parent: int | None) -> None:
    """Make a tree removable: an agent's tool may leave folders without the write bit. Each folder is opened with no
    link followed, so a swapped-in link changes nothing outside."""
    fd = os.open(name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        os.chmod(f"/proc/self/fd/{fd}", 0o700)
        listing = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
        try:
            with os.scandir(listing) as entries:
                for e in entries:
                    if e.is_dir(follow_symlinks=False):
                        _unlock(e.name, listing)
        finally:
            os.close(listing)
    finally:
        os.close(fd)


def remove(data_dir: Path | str, path: Path | str) -> None:
    """Delete one run's folder. Never raises: a folder that stays is logged and tried again at the next start."""
    r, p = root(data_dir), Path(path)
    if p.parent != r or not p.name.startswith(PREFIX) or not _private(r) or _own_dir(p) is None:
        log.warning("not a run scratch folder, left alone: %s", p.name)
        return
    try:
        try:
            shutil.rmtree(p)
        except PermissionError:
            _unlock(str(p), None)
            shutil.rmtree(p)
    except (OSError, RecursionError) as ex:
        log.warning("a run scratch folder could not be removed: %s: %s", p.name, type(ex).__name__)


def sweep(data_dir: Path | str) -> None:
    """Remove what earlier processes left. Only at startup, when no run is live."""
    r = root(data_dir)
    if not _private(r):
        return
    try:
        names = os.listdir(r)
    except OSError as ex:
        log.warning("the run scratch folder cannot be listed: %s", type(ex).__name__)
        return
    for name in names:
        if name.startswith(PREFIX):
            remove(data_dir, r / name)
