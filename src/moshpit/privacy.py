"""Keep the person behind moshpit out of project repos (L-69).

A project repo is shared. The OS user name, an email, a personal name or a home path must not reach it.
"""

import getpass
import logging
import re
from pathlib import Path

log = logging.getLogger(__name__)

NEUTRAL = "po"
_warned: set[str] = set()


def os_user() -> str:
    try:
        return getpass.getuser()
    except Exception:  # no user entry for this uid
        return ""


def is_personal(value: str | None) -> bool:
    """True for an empty value, the OS user name, an email, or anything with a space (a personal name)."""
    v = (value or "").strip()
    if not v or "@" in v or any(c.isspace() for c in v):
        return True
    return v.lower() == os_user().lower()


NEUTRAL_GIT = ["-c", "user.name=moshpit", "-c", "user.email=moshpit@localhost"]


def git_identity_args(local_name: str | None, local_email: str | None) -> list[str]:
    """Git `-c` args for a moshpit commit. A neutral identity set in the repo itself is kept; anything else
    (none set, so git would use the global user, or a personal one) is replaced by the neutral identity."""
    email_user = (local_email or "").strip().split("@")[0].lower()
    if is_personal(local_name) or not email_user or email_user == os_user().lower():
        return list(NEUTRAL_GIT)
    return []


def neutral_actor(value: str | None) -> str:
    """The actor id to record: `value` if it is neutral, else "po". Warns once per rejected value."""
    if not is_personal(value):
        return (value or "").strip()
    if (value or "").strip() and value not in _warned:
        _warned.add(value)
        log.warning("actor %r looks personal; using %r instead", "<hidden>", NEUTRAL)
    return NEUTRAL


def scrub_paths(text: str | None) -> str:
    """Replace the user's home directory prefix with "~" (so /home/alex/x becomes ~/x)."""
    if not text:
        return text or ""
    user = os_user()
    prefixes = {str(Path.home()).rstrip("/")}
    if user:
        prefixes |= {f"/home/{user}", f"/Users/{user}"}
    for p in sorted((p for p in prefixes if len(p) > 1), key=len, reverse=True):
        text = re.sub(re.escape(p) + r"(?![\w.-])", "~", text)
    return text
