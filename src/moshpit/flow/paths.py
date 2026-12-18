"""Repo-relative path lists a task owns: one cleaning rule shared by every caller.

Entries stay literal: a `*` is a plain character, as in the dispatcher's overlap check.
"""

import posixpath
import re

_DRIVE = re.compile(r"^[A-Za-z]:")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
MAX_OWNS = 200
MAX_ENTRY = 500


def normalise_owns(owns: list[str]) -> list[str]:
    """Clean each entry (`./x`, `x//y`, `x/`, backslashes, `a/../b`) and drop repeats, keeping order.

    Raises ValueError naming the first bad entry: empty, absolute, outside the repo (`..`),
    or the whole repo (`.`), which a direct task may not claim.
    """
    if len(owns) > MAX_OWNS:
        raise ValueError(f"owns has {len(owns)} entries; the limit is {MAX_OWNS}")
    out: list[str] = []
    seen: set[str] = set()
    for raw in owns:
        if len(raw) > MAX_ENTRY:
            raise ValueError(f"owns entry is {len(raw)} characters; the limit is {MAX_ENTRY}")
        if _CONTROL.search(raw):
            raise ValueError("owns entry has a control character")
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
        if clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def normalise_stored(owns: list[str]) -> list[str]:
    """Same cleaning for owns already in the database, which may predate it: an entry that fails stays as stored."""
    out: list[str] = []
    for raw in owns:
        try:
            out.extend(normalise_owns([raw]))
        except (ValueError, TypeError, AttributeError):
            out.append(raw)
    return out
