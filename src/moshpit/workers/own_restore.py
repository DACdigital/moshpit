"""A builder that undoes its own uncommitted change to one file of its task folder needs no card.

`git checkout F` may also mean a branch, so the text of the agent is never what runs: `restore_command` is. It runs in
the shell of the agent, in its sandbox; moshpit itself runs no git here."""

import os
import re
import shlex
import stat

# One file, written plainly: no quote, glob, expansion, pathspec magic or option.
_FORM = re.compile(r"git (?:checkout|restore) (?:-- )?([A-Za-z0-9_.,@%+][A-Za-z0-9_.,/@%+=-]*)")


def restored_file(command: str, workdir: str) -> str | None:
    """The file `command` puts back from the index, or None when it does anything else or more: it must be a regular
    file inside `workdir`, reached through no link, with no part whose name starts with a dot."""
    found = _FORM.fullmatch(command.strip(" \t\n"))
    if not found:
        return None
    path = found.group(1)
    if any(part.startswith(".") for part in path.split("/")):  # git's folder, tool settings, shell files, `..`
        return None
    full = os.path.join(os.path.realpath(workdir), path)
    try:
        regular = stat.S_ISREG(os.lstat(full).st_mode)
    except (OSError, ValueError):
        return None
    return path if regular and os.path.realpath(full) == full else None


def spellings(path: str) -> list[str]:
    """Every way `restored_file` lets a call name `path`: a rule on any of them holds for all."""
    return [f"git {verb} {end}{path}" for verb in ("checkout", "restore") for end in ("", "-- ")]


def restore_command(path: str) -> str:
    """What runs for `restored_file`: the index copy of this file only, never a branch or a pattern, and no hook."""
    return ("git --literal-pathspecs -c core.hooksPath=/dev/null -c core.fsmonitor= checkout -- "
            + shlex.quote(path))
