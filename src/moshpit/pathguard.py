"""The one check for a folder path that comes from outside: the folder dialog and a typed repo path both use it.

A path passes only if it is absolute, has no `..`, resolves (symlinks followed) to a folder that is equal to or
under an allowed root, and is not under a denied folder. Anything else is refused with a stable code.
"""

import os
from pathlib import Path

from moshpit import userconfig


class FsError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _real(p: str | Path) -> Path:
    return Path(os.path.realpath(p))


def allowed_roots() -> list[Path]:
    return [_real(r) for r in userconfig.fs_roots()]


def denied_dirs(data_dir: Path | str | None) -> list[Path]:
    home = Path.home()
    out = [home / ".ssh", home / ".config", home / ".moshpit"]
    if data_dir:
        out.append(Path(data_dir))
    return [_real(d) for d in out]


def _under(path: Path, base: Path) -> bool:
    return path == base or base in path.parents  # by path components, never by string prefix


def check_dir(raw: object, data_dir: Path | str | None, *, must_exist: bool = True) -> Path:
    """Return the real path of `raw`, or raise FsError. With must_exist=False the folder may be missing."""
    if not isinstance(raw, str) or not raw or "\0" in raw:
        raise FsError(400, "PATH_INVALID", "the path is empty or has a NUL byte")
    if not os.path.isabs(raw):
        raise FsError(400, "PATH_INVALID", "the path must be absolute")
    if ".." in raw.split("/"):
        raise FsError(400, "PATH_INVALID", "the path must not contain '..'")
    real = _real(raw)
    if not any(_under(real, root) for root in allowed_roots()):
        raise FsError(403, "PATH_OUTSIDE_ROOTS", "that folder is outside the allowed folders")
    if any(_under(real, d) for d in denied_dirs(data_dir)):
        raise FsError(403, "PATH_DENIED", "that folder is not allowed")
    if real.exists() and not real.is_dir():
        raise FsError(400, "PATH_NOT_A_DIRECTORY", "that path is not a folder")
    if must_exist and not real.exists():
        raise FsError(404, "PATH_NOT_FOUND", "that folder does not exist")
    return real
