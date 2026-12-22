"""The one rule for a main branch name, used by `moshpit init` and by the push mirror, and the one pattern of a name
part, which the git runner uses too. No git call."""

import re

# One part of a name: it starts with a letter or digit, also after each dot. So no part starts or ends with a dot or
# starts with "-" or "_", and no ".." occurs.
SEG = r"[A-Za-z0-9][A-Za-z0-9_-]*(?:\.[A-Za-z0-9][A-Za-z0-9_-]*)*"
_PART = re.compile(SEG)
MAX_LENGTH = 200  # git cannot store a ref part much over this: it is a file name, with ".lock" added


def refusal(name: str) -> str | None:
    """Why `name` cannot be a main branch: "long" (over MAX_LENGTH), "task" (the names of the task branches), "bad"
    (anything else), or None when it can."""
    if not isinstance(name, str):
        return "bad"
    if len(name) > MAX_LENGTH:
        return "long"
    if name == "HEAD" or any(not _PART.fullmatch(part) or part.endswith(".lock") for part in name.split("/")):
        return "bad"
    return "task" if name.split("/")[0] == "task" else None
