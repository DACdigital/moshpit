"""Startup rules for the environment moshpit is started with.

Forge tokens live in files (integrations/forge_config.py), never in an environment. The kernel keeps the initial
environment of a process in `/proc/<pid>/environ`, and every child of moshpit that runs as the same user can read it
there, so removing a variable from `os.environ` does not help. moshpit therefore REFUSES to start when it holds one:

- any `MOSHPIT_FORGE_*` variable, always;
- `GH_TOKEN` or `GITHUB_TOKEN`, when forge mode is on for a project.

Both checks read `/proc/self/environ` (the start environment), not `os.environ`. `moshpit.main` makes the first check
before anything else runs; `create_app` makes both, so a server started by `uvicorn --factory` or a script is covered.
Credentials that moshpit does not use itself (cloud keys, the ssh agent) only give a warning: no child gets them."""

import logging
import os
import sqlite3
from collections.abc import Iterable

log = logging.getLogger("moshpit.startup")

FORGE_PREFIX = "MOSHPIT_FORGE_"
GITHUB_TOKEN_NAMES = ("GH_TOKEN", "GITHUB_TOKEN")
WARN_PREFIXES = ("AWS_", "GOOGLE_", "AZURE_")
WARN_NAMES = ("SSH_AUTH_SOCK",)


class StartupRefused(RuntimeError):
    """moshpit will not start. The text names variables, never their values."""


def start_env_names() -> set[str]:
    """The names in the environment this process was started with (`/proc/self/environ`). Where /proc is not there
    (not Linux) the names of `os.environ`: the best that can be read."""
    try:
        with open("/proc/self/environ", "rb") as f:
            raw = f.read()
    except OSError:
        return set(os.environ)
    return {item.split(b"=", 1)[0].decode("utf-8", "replace") for item in raw.split(b"\0") if item}


def forge_names(names: Iterable[str] | None = None) -> list[str]:
    return sorted(n for n in (start_env_names() if names is None else names) if n.startswith(FORGE_PREFIX))


def refuse_forge_env() -> None:
    """Raise StartupRefused when the start environment has a MOSHPIT_FORGE_* variable."""
    names = forge_names()
    if names:
        raise StartupRefused(f"{', '.join(names)} is set in the environment of moshpit. Forge tokens are read from "
                             "files: move the token to <data dir>/forge/<name>.token and unset the variable.")


def refuse_github_token_env(conn: sqlite3.Connection) -> None:
    """Raise StartupRefused when GH_TOKEN or GITHUB_TOKEN is set and any project has a forge section. Called by
    `create_app` right after the database is open, so before any agent or project command can run. A project added
    to forge mode while moshpit runs is not seen here; no agent or project command gets these names in any case."""
    names = sorted(n for n in start_env_names() if n in GITHUB_TOKEN_NAMES)
    if not names:
        return
    from moshpit.integrations import forge_config  # imported here: startup is imported first, before the rest

    for row in conn.execute("SELECT * FROM project ORDER BY id"):
        if forge_config.forge_mode(conn, dict(row)).code != "absent":  # any forge section: valid or not, approved or not
            raise StartupRefused(f"{', '.join(names)} is set in the environment of moshpit, and project " + row["id"] +
                                 " has a forge section. moshpit passes each project its own token from a file: "
                                 "move the token to <data dir>/forge/<name>.token and unset the variable.")


def warn_credential_env() -> list[str]:
    """Log the names (never the values) of cloud credentials and the ssh agent in the start environment. A warning
    only: moshpit hands none of them to an agent or a project command."""
    names = sorted(n for n in start_env_names() if n.startswith(WARN_PREFIXES) or n in WARN_NAMES)
    if names:
        log.warning("%s is set in the environment of moshpit; no agent or project command gets it, but moshpit does "
                    "not need it either", ", ".join(names))
    return names
