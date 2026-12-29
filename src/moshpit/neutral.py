"""The folder moshpit starts its own host programs in: `<data dir>/neutral`, private, and in no project.

A program such as npx or the claude CLI reads settings from the folder it starts in (`.npmrc`, `.claude/`), so one
that moshpit starts for itself must not inherit the folder the server was started in. moshpit puts nothing into this
one. A command that is about a project (git, a gate command, an agent run) starts where that project needs it.
"""

import os
import stat
from pathlib import Path

from moshpit.db import default_db_path

_data_dir: Path | None = None  # set by `use` where the data dir is chosen


class Refused(OSError):
    """The folder cannot be used, so the program is not started. `reason` is what to show: one of the sentences
    below, which name the condition and never a path."""

    @property
    def reason(self) -> str:
        return str(self.args[0])


def use(data_dir: Path | str) -> None:
    global _data_dir
    _data_dir = Path(data_dir).resolve()


def folder() -> str:
    """Made and checked at every use. Raises Refused when it is not a real folder of this user with mode 0700."""
    where = "the folder moshpit starts programs in (neutral, in the data dir)"
    d = (_data_dir or default_db_path().resolve().parent) / "neutral"
    try:
        d.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.mkdir(d, 0o700)
        except FileExistsError:
            pass
        st = d.lstat()
    except OSError:
        raise Refused(f"{where} cannot be made: check the data dir") from None
    if not stat.S_ISDIR(st.st_mode):  # a symlink too: lstat does not follow it
        raise Refused(f"{where} is a symlink or not a folder: remove it")
    if st.st_uid != os.getuid():
        raise Refused(f"{where} is not owned by this user: remove it")
    if stat.S_IMODE(st.st_mode) != 0o700:
        raise Refused(f"{where} has mode {stat.S_IMODE(st.st_mode):04o}, not 0700: run `chmod 700` on it")
    return str(d)
