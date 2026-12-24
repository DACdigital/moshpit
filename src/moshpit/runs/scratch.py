"""One scratch folder per run: its TMPDIR. It lives beside the data dir, not in it, because a run may not read the
data dir. The process of a run holds a lock on its folder while the run lives. moshpit deletes only its own prefixed
folders in its own private roots, and never follows a link."""

import contextlib
import fcntl
import logging
import os
import shutil
import stat
import tempfile
from collections.abc import Iterator
from pathlib import Path

log = logging.getLogger(__name__)
PREFIX = "run-"


def beside(data_dir: Path | str, suffix: str) -> Path:
    d = Path(data_dir).resolve()
    return d.parent / f"{d.name}-{suffix}"


def root(data_dir: Path | str) -> Path:
    return beside(data_dir, "scratch")


def own_dir(p: Path) -> os.stat_result | None:
    """The stat of `p` when it is a real folder (not a link) of this user, else None."""
    try:
        st = p.lstat()
    except OSError:
        return None
    return st if stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() else None


def is_private(p: Path) -> bool:
    st = own_dir(p)
    return st is not None and stat.S_IMODE(st.st_mode) == 0o700


@contextlib.contextmanager
def making(suffix: str) -> Iterator[None]:
    """Say what to do, with no path, when a run folder cannot be made."""
    try:
        yield
    except OSError:
        raise RuntimeError(f"the run {suffix} folder (<data dir>-{suffix}) cannot be made: make the parent folder of "
                           "the data dir writable for this user, and check that the disk is not full") from None


def private_root(data_dir: Path | str, suffix: str) -> Path:
    """Make the root `<data dir>-suffix` if it is missing; refuse one that is not a private folder of this user."""
    r = beside(data_dir, suffix)
    with making(suffix):
        with contextlib.suppress(FileExistsError):
            os.mkdir(r, 0o700)
        if is_private(r):
            return r
    raise RuntimeError(f"the run {suffix} folder (<data dir>-{suffix}) must be a folder of this user with mode 0700, "
                       "not a link")


def _lock(p: Path, how: int) -> int:
    """An fd that holds the lock `how` of the folder `p`; it raises BlockingIOError when another one is in the way."""
    fd = os.open(p, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, how | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise
    return fd


def take(p: Path, how: int = fcntl.LOCK_EX) -> int | None:
    """The fd of the lock `how` on the folder `p`, or None when it is held or `p` is no folder."""
    try:
        try:
            return _lock(p, how)
        except PermissionError:  # closed by its run: this one folder is opened again, then asked for the lock
            with _reopened(p):
                return _lock(p, how)
    except OSError:
        return None


def create(data_dir: Path | str) -> tuple[Path, int]:
    """A new run folder and the fd of its lock, which the caller closes after it removed the folder."""
    r = private_root(data_dir, "scratch")
    with making("scratch"):
        # Locked under a name no sweep looks at, then given its run name: a run- folder is never seen unlocked.
        new = Path(tempfile.mkdtemp(prefix="new-", dir=r))
        fd = _lock(new, fcntl.LOCK_EX)
        p = r / (PREFIX + new.name.removeprefix("new-"))
        os.rename(new, p)
    return p, fd


@contextlib.contextmanager
def _reopened(path: Path | str, parent: int | None = None) -> Iterator[int]:
    """Give one folder mode 0700, with no link followed; an O_PATH fd of it."""
    fd = os.open(path, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        os.chmod(f"/proc/self/fd/{fd}", 0o700)
        yield fd
    finally:
        os.close(fd)


def unlock(path: Path | str, parent: int | None = None) -> None:
    """Make a tree removable: an agent's tool may leave folders closed. Each folder is opened with no link followed,
    so a swapped-in link changes nothing outside. Only for `remove_in`: a very deep tree raises RecursionError."""
    with _reopened(path, parent) as fd:
        listing = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
        try:
            with os.scandir(listing) as entries:
                for e in entries:
                    if e.is_dir(follow_symlinks=False):
                        unlock(e.name, listing)
        finally:
            os.close(listing)


def remove_in(r: Path, path: Path | str, prefix: str) -> None:
    """Delete the folder `path` of the root `r`. Never raises: one that stays is logged and tried again later."""
    p = Path(path)
    if p.parent != r or not p.name.startswith(prefix) or not is_private(r):
        log.warning("not a folder moshpit made, left alone: %s", p.name)
        return
    try:
        try:
            shutil.rmtree(p)
        except PermissionError:
            unlock(p)
            shutil.rmtree(p)
    except (OSError, RecursionError) as ex:
        log.warning("a run folder could not be removed: %s: %s", p.name, type(ex).__name__)


def names_in(r: Path, prefix: str) -> list[str]:
    """The `prefix` names in the root `r`; none when it is missing or not private."""
    if not is_private(r):
        return []
    try:
        return [n for n in os.listdir(r) if n.startswith(prefix)]
    except OSError as ex:
        log.warning("a run folder root cannot be listed: %s", type(ex).__name__)
        return []


def remove(data_dir: Path | str, path: Path | str) -> None:
    remove_in(root(data_dir), path, PREFIX)


def sweep(data_dir: Path | str) -> None:
    """Remove the run folders that no live process holds: what a crash left."""
    r = root(data_dir)
    for name in names_in(r, PREFIX):  # other names are not opened: a new- folder is one a run is still making
        fd = take(r / name)
        if fd is not None:
            try:
                remove(data_dir, r / name)
            finally:
                os.close(fd)
