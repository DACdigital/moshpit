"""Startup hook: moshpit's own environment never holds a forge token.

Forge tokens live in files (integrations/forge_config.py). A `MOSHPIT_FORGE_*` variable in the environment of the
process is a leftover of the old setup, or a mistake. Removing it from `os.environ` is not enough: the kernel keeps
the initial environment in `/proc/<pid>/environ`, and every project command runs as a child of the same user and can
read it. So moshpit re-executes itself, same argv, without the variables. `moshpit.main` calls this first, before any
other import; `create_app` refuses to start when a variable is still there (a server not started by `main`)."""

import logging
import os
import sys
from collections.abc import Callable, MutableMapping, Sequence

log = logging.getLogger("moshpit.startup")

PREFIX = "MOSHPIT_FORGE_"
MARKER = "MOSHPIT_ENV_SCRUBBED"  # set on the re-executed process: a second exec would be a loop


def forge_names(environ: MutableMapping[str, str] | None = None) -> list[str]:
    env = os.environ if environ is None else environ
    return sorted(k for k in env if k.startswith(PREFIX))


def scrub_forge_env(environ: MutableMapping[str, str] | None = None, *, execve: Callable = os.execve,
                    orig_argv: Sequence[str] | None = None) -> list[str]:
    """Remove every MOSHPIT_FORGE_* variable. If any was set, re-execute the process without them (same argv).
    Returns the names found (only reached when no exec happened). Logs one warning with names, never values."""
    env = os.environ if environ is None else environ
    names = forge_names(env)
    if not names:
        return []
    again = env.get(MARKER) == "1"
    log.warning("removed %s from the environment of moshpit; forge tokens are read from files, not from the "
                "environment%s", ", ".join(names), " (not re-executing: this is already a re-executed process)" if again else "")
    for n in names:
        del env[n]
    if again:  # already re-executed once and the variables are back: no loop
        return names
    env[MARKER] = "1"
    argv = list(orig_argv if orig_argv is not None else sys.orig_argv)
    try:
        execve(sys.executable, [sys.executable, *argv[1:]], dict(env))
    except OSError:
        log.warning("moshpit could not re-execute itself; its /proc environ may still hold the removed variables")
    return names


def require_clean_env(environ: MutableMapping[str, str] | None = None) -> None:
    """For a server that did not start through `main` (uvicorn on the factory, a script): refuse to run."""
    names = forge_names(environ)
    if names:
        raise RuntimeError(f"{', '.join(names)} is set: forge tokens are files, not environment variables. "
                           "Unset it, or start moshpit with `moshpit serve`, which removes it.")
