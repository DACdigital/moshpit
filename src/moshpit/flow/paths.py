"""Repo-relative path lists a task owns: one cleaning rule shared by every caller.

Entries stay literal: a `*` is a plain character, as in the dispatcher's overlap check.
"""

import posixpath
import re

_DRIVE = re.compile(r"^[A-Za-z]:")


def normalise_owns(owns: list[str]) -> list[str]:
    """Clean each entry (`./x`, `x//y`, `x/`, backslashes, `a/../b`) and drop repeats, keeping order.

    Raises ValueError naming the first bad entry: empty, absolute, outside the repo (`..`),
    or the whole repo (`.`), which a direct task may not claim.
    """
    out: list[str] = []
    for raw in owns:
        entry = raw.strip().replace("\\", "/")
        if not entry:
            raise ValueError("owns entry is empty")
        if entry.startswith("/") or _DRIVE.match(entry):
            raise ValueError(f"owns entry '{raw}' is an absolute path; use a path inside the repo")
        clean = posixpath.normpath(entry)
        if clean == ".." or clean.startswith("../"):
            raise ValueError(f"owns entry '{raw}' leaves the repo")
        if clean == ".":
            raise ValueError(f"owns entry '{raw}' is the whole repo; list the files or folders the task changes")
        if clean not in out:
            out.append(clean)
    return out
