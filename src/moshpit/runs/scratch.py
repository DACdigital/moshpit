"""One scratch folder per run: its TMPDIR. It lives beside the data dir, not in it, because a run may not read the
data dir. moshpit deletes only its own prefixed folders in its own private roots, and never follows a link."""

import contextlib
import logging
import os
import shutil
import stat
import tempfile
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


def private_root(r: Path) -> Path:
    """Make the root `r` if it is missing; refuse one that is not a private folder of this user."""
    with contextlib.suppress(FileExistsError):
        os.mkdir(r, 0o700)
    if not is_private(r):
        raise RuntimeError(f"the run {r.name.rsplit('-', 1)[-1]} folder beside the data dir must be a folder of this "
                           "user with mode 0700, not a link")
    return r


def create(data_dir: Path | str) -> Path:
    return Path(tempfile.mkdtemp(prefix=PREFIX, dir=private_root(root(data_dir))))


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


def remove_in(r: Path, path: Path | str, prefix: str) -> None:
    """Delete the folder `path` of the root `r`. Never raises: one that stays is logged and tried again later."""
    p = Path(path)
    if p.parent != r or not p.name.startswith(prefix) or not is_private(r) or own_dir(p) is None:
        log.warning("not a folder moshpit made, left alone: %s", p.name)
        return
    try:
        try:
            shutil.rmtree(p)
        except PermissionError:
            _unlock(str(p), None)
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
    """Remove what earlier processes left. Only at startup, when no run is live."""
    r = root(data_dir)
    for name in names_in(r, PREFIX):
        remove_in(r, r / name, PREFIX)
