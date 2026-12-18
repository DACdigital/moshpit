"""Keep the person behind moshpit out of project repos.

A project repo is shared. The OS user name, an email, a personal name or a home path must not reach it.
"""

import getpass
import logging
import os
import re
from collections.abc import Mapping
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
    email = (local_email or "").strip().lower()
    # Only addresses that reach no person: a noreply address of a forge can carry a personal handle.
    neutral_email = email.endswith(".invalid") or email.endswith("@localhost")
    if is_personal(local_name) or not neutral_email:
        return list(NEUTRAL_GIT)
    return []


GIT_IDENTITY_ENV = ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL")


FORGE_ENV_PREFIX = "MOSHPIT_FORGE_"


def forge_free_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """A copy of the environment (the process one by default) without any MOSHPIT_FORGE_* variable. The forge
    tokens are for moshpit only: every child that runs project or agent-written code gets this env."""
    src = os.environ if base is None else base
    return {k: v for k, v in src.items() if not k.startswith(FORGE_ENV_PREFIX)}


def git_env(base: dict | None = None) -> dict:
    """The environment for moshpit's git calls, without identity variables: they would beat `-c user.*`.
    Forge tokens are dropped too: a git hook or filter is code of the project."""
    # GIT_CONFIG_* can set user.name or user.email too, on the path where no -c identity is passed.
    return {k: v for k, v in forge_free_env(base).items()
            if k not in GIT_IDENTITY_ENV and not k.startswith("GIT_CONFIG_")}


def neutral_actor(value: str | None) -> str:
    """The actor id to record: `value` if it is neutral, else "po". Warns once per rejected value."""
    if not is_personal(value):
        return (value or "").strip()
    if value and value.strip() and value not in _warned:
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
        # only at a path start: not after a path character, so /mnt/home/alex/x stays as it is
        text = re.sub(r"(?:(?<![\w./-])|(?<=file://))" + re.escape(p) + r"(?![\w.-])", "~", text)
    return text


def scrub_data(value):
    """scrub_paths over every string in nested dicts and lists. Do this before a YAML dump, not after:
    a bare ~ in YAML text reads back as null."""
    if isinstance(value, str):
        return scrub_paths(value)
    if isinstance(value, dict):
        return {k: scrub_data(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_data(v) for v in value]
    return value


def expand_home(ref: str | None) -> str:
    """Undo scrub_paths for a local ref that is about to be read: ~/x becomes the real path."""
    ref = (ref or "").strip()
    return str(Path(ref).expanduser()) if ref == "~" or ref.startswith("~/") else ref
