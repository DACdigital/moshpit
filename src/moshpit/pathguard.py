"""The one check for a folder path that comes from outside: the folder dialog and a typed repo path both use it.

A path passes only if it is absolute, has no `..`, resolves (symlinks followed) to a folder that is equal to or
under an allowed root, and is not under a denied folder and does not contain one. Anything else is refused with a stable code.
"""

import os
from pathlib import Path
from typing import NamedTuple

from moshpit import userconfig


class FsError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _real(p: str | Path) -> Path:
    return Path(os.path.realpath(p))


def allowed_roots() -> list[Path]:
    """The real allowed roots. An invalid `fs.roots` raises FsError (never a fallback to home)."""
    try:
        return [_real(r) for r in userconfig.fs_roots()]
    except userconfig.ConfigError as e:
        raise FsError(409, "FS_ROOTS_INVALID", f"{e}. Fix the config file; moshpit will not guess a folder.") from None


class Denied(NamedTuple):
    path: Path  # real path
    below: bool  # True: the folder and everything under it. False: the folder and anything that holds it


def denied_dirs(db_path: Path | str, data_dir: Path | str | None = None) -> list[Denied]:
    """The ONE denied set, for REST and MCP registration and for `moshpit init`. Built from the locations in use:
    the db's folder (`db_path`), the config file's folder, the run data dir (default ~/.moshpit), plus the fixed
    home folders. A project folder may not be one of them, nor hold one. The credential folders (~/.gnupg, ...) are
    not here yet: they are one more entry in `fixed`."""
    home = Path.home()
    fixed = [home / ".ssh", home / ".config", home / ".moshpit", Path(data_dir) if data_dir else home / ".moshpit"]
    # Locations moshpit keeps its own state in. A project folder below one of them exposes nothing (an agent works in
    # its own folder), so only the folder itself and its parents are refused.
    state = [Path(db_path).expanduser().parent, userconfig.path().parent]
    return [Denied(_real(d), True) for d in fixed] + [Denied(_real(d), False) for d in state]


def _under(path: Path, base: Path) -> bool:
    return path == base or base in path.parents  # by path components, never by string prefix


def _has_control(raw: str) -> bool:
    return any(ord(c) < 32 or 0x7F <= ord(c) <= 0x9F for c in raw)


def check_dir(raw: object, data_dir: Path | str | None, *, db_path: Path | str, must_exist: bool = True) -> Path:
    """Return the real path of `raw`, or raise FsError. With must_exist=False the folder may be missing.

    Refused: a path that is not absolute, has `..` or a control character, is outside every allowed root, is at
    or under a denied folder, or CONTAINS a denied folder (home holds ~/.ssh: working over home is working over it).
    Every OS error on the way (a loop, no permission, bad bytes) is a plain refusal, never a 500.
    """
    if not isinstance(raw, str) or not raw:
        raise FsError(400, "PATH_INVALID", "the path is empty")
    if "\0" in raw or _has_control(raw):
        raise FsError(400, "PATH_INVALID", "the path has a control character (a NUL byte, a newline or similar)")
    if not os.path.isabs(raw):
        raise FsError(400, "PATH_INVALID", "the path must be absolute")
    if ".." in raw.split("/"):
        raise FsError(400, "PATH_INVALID", "the path must not contain '..'")
    try:
        raw.encode("utf-8")  # a lone surrogate cannot be stored or sent
        real = _real(raw)
        roots = allowed_roots()
        if not any(_under(real, root) for root in roots):
            raise FsError(403, "PATH_OUTSIDE_ROOTS", "that folder is outside the allowed folders")
        for d, below in denied_dirs(db_path, data_dir):
            if _under(real, d) and (below or real == d):
                raise FsError(403, "PATH_DENIED", "that folder is not allowed")
            if _under(d, real):
                raise FsError(403, "PATH_DENIED", "that folder holds a folder moshpit keeps private; choose a subfolder")
        real.stat()  # a loop or a missing permission raises here
        exists = True
    except FileNotFoundError:
        exists = False
    except NotADirectoryError:
        raise FsError(400, "PATH_NOT_A_DIRECTORY", "that path is not a folder") from None
    except UnicodeError:
        raise FsError(400, "PATH_INVALID", "the path is not valid UTF-8") from None
    except PermissionError:
        raise FsError(403, "PATH_DENIED", "moshpit may not read that folder") from None
    except OSError:  # ELOOP, ENAMETOOLONG and the like
        raise FsError(400, "PATH_INVALID", "that path cannot be resolved (a symlink loop or a name that is too long)") from None
    if exists and not real.is_dir():
        raise FsError(400, "PATH_NOT_A_DIRECTORY", "that path is not a folder")
    if must_exist and not exists:
        raise FsError(404, "PATH_NOT_FOUND", "that folder does not exist")
    return real
