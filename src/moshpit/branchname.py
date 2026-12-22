"""The one rule for a main branch name, used by `moshpit init` and by the push mirror. No git call."""

import re

MAX_LENGTH = 200  # git cannot store a ref part much over this: it is a file name, with ".lock" added
_CHARS = re.compile(r"[A-Za-z0-9._/-]+")


def refusal(name: str) -> str | None:
    """Why `name` cannot be a main branch: "long" (over MAX_LENGTH), "task" (the names of the task branches), "bad"
    (anything else), or None when it can."""
    if isinstance(name, str) and len(name) > MAX_LENGTH:
        return "long"
    if not isinstance(name, str) or not _CHARS.fullmatch(name) or name.startswith("-") or ".." in name or name == "HEAD":
        return "bad"
    if name.endswith(".") or any(not part or part.startswith(".") or part.endswith(".lock")
                                 for part in name.split("/")):  # an empty part: "//", or a slash at an end
        return "bad"
    return "task" if name.split("/")[0] == "task" else None
