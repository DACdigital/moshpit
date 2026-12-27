"""Build needs a test_command: the words for the card and the notices, and the role that can write the setting."""

import os
import re
import shlex
import shutil
import sqlite3
from pathlib import Path

from moshpit import commands
from moshpit.flow.plan import DEFAULT_ROLE, NOT_BUILDERS

FIX = "Set test_command in project.yaml"
ACCEPT = "accept it on the project home page, then retry the review"  # a retry before that is refused
# What the shell or python itself prints when the command cannot start; exit 127 is checked apart. Anchored to the
# start of a line and to the program's name, so a test that prints "cannot open display" does not match.
PROGRAM = r"(?:\S*/)?(?:(?:ba|da|z)?sh|python[\d.]*)"  # subprocess runs the shell as /bin/sh
COMMAND_MISSING = re.compile(rf"^{PROGRAM}\b[^\n]*?: (?:cannot open\s|can't open file|[^\n]*command not found)",
                             re.M)


def merge_first(main: str) -> str:
    return f"merge {main} into the task branch"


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
    why = commands.waiting(c, pid, "test")
    if why:
        return why.rstrip(".")
    role = writer_role(c, pid)
    if role:
        return f"{FIX} (role: {role}), {ACCEPT}"
    return f"{FIX}. The crew has no role that can write files, so set it yourself, {ACCEPT}"


def setup_text(c: sqlite3.Connection, pid: str) -> str | None:
    """Words for the card and the notice while the project is in Build with no accepted test command, else None."""
    p = c.execute("SELECT current_phase FROM project WHERE id = ?", (pid,)).fetchone()
    if not p or p["current_phase"] != "build" or commands.get(c, pid, "test") is not None:
        return None
    return fix_text(c, pid) + "."


def _first_word(argv: list[str]) -> str:
    """The program: the first word of the line when the command is a shell line."""
    if argv[:2] != ["sh", "-c"] or len(argv) < 3:
        return argv[0] if argv else ""
    command = argv[2]
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    return words[0] if words else ""


def _command_itself_missing(log: str, word: str, worktree: Path | str | None) -> bool:
    """The shell, or the sandbox when no shell runs the command, says the first word of the test command was not
    found, and the branch does not have it. A command the branch has (a venv python that links outside the sandbox)
    or a tool the command runs inside is not a missing file in the branch."""
    if not word or word.startswith("/"):  # an absolute path is the machine's, never the branch's
        return False
    said = re.search(rf"^(?:{PROGRAM}(?::\s*\d+)?:|bwrap: execvp) {re.escape(word)}: "
                     r"(?:not found|No such file or directory)\s*$", log, re.M)
    return bool(said) and not (worktree is not None and os.path.lexists(Path(worktree) / word))


def _command_level(r: dict, word: str, worktree: Path | str | None) -> bool:
    """The run failed because the command itself could not start: it was not found (exit 127 from a shell, 1
    from the sandbox, named in the output), or the shell or python could not open the script it was told to run. A
    test that runs and misses its own fixture is not this."""
    log = r.get("log_tail", "")
    if r.get("exit_code") in (1, 127) and _command_itself_missing(log, word, worktree):
        return True
    return bool(COMMAND_MISSING.search(log))


def cannot_start(results: list[dict], command: list[str], worktree: Path | str | None = None) -> str | None:
    """A sentence when every failed run is the test program itself not starting, though this computer has it on the
    PATH: the sandbox does not show it, and merging main would not help."""
    word = _first_word(command)
    failed = [r for r in results if r["outcome"] != "pass"]
    if "/" not in word and shutil.which(word) and failed and all(
            r.get("exit_code") in (1, 127) and _command_itself_missing(r.get("log_tail", ""), word, worktree)
            for r in failed):
        return f"{word} cannot start in the sandbox"
    return None


def missing_in_branch(results: list[dict], command: list[str], worktree: Path | str | None = None) -> bool:
    """Every failed run is command-level: main's test command in a branch cut before the command existed.
    One failure of another kind (a test failing for its own reason, or an eval) means no hint."""
    word = _first_word(command)
    failed = [r for r in results if r["outcome"] != "pass"]
    return bool(failed) and all(_command_level(r, word, worktree) for r in failed)
