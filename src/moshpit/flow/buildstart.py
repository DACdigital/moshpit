"""Build needs a test_command: the words for the card and the notices, and the role that can write the setting."""

import os
import re
import shlex
import sqlite3
from pathlib import Path

from moshpit.flow.plan import DEFAULT_ROLE, NOT_BUILDERS

FIX = "Set test_command in project.yaml"
REBASE = "rebase the task branch on main"
# What the shell or python itself prints when the command cannot start; exit 127 is checked apart. Anchored to the
# start of a line and to the program's name, so a test that prints "cannot open display" does not match.
PROGRAM = r"(?:\S*/)?(?:(?:ba|da|z)?sh|python[\d.]*)"  # subprocess runs the shell as /bin/sh
COMMAND_MISSING = re.compile(rf"^{PROGRAM}\b[^\n]*?: (?:cannot open\s|can't open file|[^\n]*command not found)",
                             re.M)


def writer_role(c: sqlite3.Connection, pid: str) -> str | None:
    """The role that sets test_command: devops if the project has it active in build mode, else the default build
    role, else the first other active build role (read from the live role table). None when no role can write."""
    ok = [r["id"] for r in c.execute("SELECT id FROM role WHERE project_id = ? AND status = 'active' AND mode = 'build'"
                                     " ORDER BY id", (pid,)) if r["id"] not in NOT_BUILDERS]
    for first in ("devops", DEFAULT_ROLE):
        if first in ok:
            return first
    return ok[0] if ok else None


def fix_text(c: sqlite3.Connection, pid: str) -> str:
    role = writer_role(c, pid)
    if role:
        return f"{FIX} (role: {role}), then ask for the review to be retried"
    return f"{FIX}. The crew has no role that can write files, so set it yourself, then ask for the review to be retried"


def setup_text(c: sqlite3.Connection, pid: str) -> str | None:
    """Words for the card and the notice while the project is in Build with no test_command, else None."""
    p = c.execute("SELECT current_phase, test_command FROM project WHERE id = ?", (pid,)).fetchone()
    if not p or p["current_phase"] != "build" or (p["test_command"] or "").strip():
        return None
    return fix_text(c, pid) + "."


def _first_word(command: str) -> str:
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    return words[0] if words else ""


def _command_itself_missing(log: str, word: str, worktree: Path | str | None) -> bool:
    """Exit 127 with the shell saying the first word of the test command was not found, and the branch does not
    have it. A command the branch has (a venv python that links outside the sandbox) or a tool the command runs
    inside is not a missing file in the branch."""
    if not word or word.startswith("/"):  # an absolute path is the machine's, never the branch's
        return False
    said = re.search(rf"^{PROGRAM}(?::\s*\d+)?: {re.escape(word)}: (?:not found|No such file or directory)\s*$",
                     log, re.M)
    return bool(said) and not (worktree is not None and os.path.lexists(Path(worktree) / word))


def _command_level(r: dict, word: str, worktree: Path | str | None) -> bool:
    """The run failed because the command itself could not start: the shell could not find it (exit 127, named in
    the output), or the shell or python could not open the script it was told to run. A test that runs and misses
    its own fixture is not this."""
    log = r.get("log_tail", "")
    if r.get("exit_code") == 127 and _command_itself_missing(log, word, worktree):
        return True
    return bool(COMMAND_MISSING.search(log))


def missing_in_branch(results: list[dict], command: str, worktree: Path | str | None = None) -> bool:
    """Every failed run is command-level: main's test command in a branch cut before the command existed.
    One failure of another kind (a test failing for its own reason, or an eval) means no hint."""
    word = _first_word(command)
    failed = [r for r in results if r["outcome"] != "pass"]
    return bool(failed) and all(_command_level(r, word, worktree) for r in failed)
