"""The folder moshpit starts its own host programs in: private, and in no project.

A program such as npx or the claude CLI reads settings from the folder it starts in (`.npmrc`, `.claude/`), so one
that moshpit starts for itself must not inherit the folder the server was started in. moshpit puts nothing into this
one. A command that is about a project (git, a gate command, an agent run) starts where that project needs it.
"""

import atexit
import os
import shutil
import tempfile

_folder: str | None = None


def folder() -> str:
    """One folder for each server process, so the CLI records one folder and not one for every call. Made again when a
    cleaner of the temp dir removed it."""
    global _folder
    if _folder is None or not os.path.isdir(_folder):
        _folder = tempfile.mkdtemp(prefix="moshpit-neutral-")  # 0700
        atexit.register(shutil.rmtree, _folder, ignore_errors=True)
    return _folder
