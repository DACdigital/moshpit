"""Build needs a test_command: the words for the card and the notices, and the role that can write the setting."""

import re
import sqlite3

from moshpit.flow.plan import DEFAULT_ROLE, NOT_BUILDERS

FIX = "Set test_command in project.yaml"
REBASE = "rebase the task branch on main"
# What the shell or python itself prints when the command cannot start; exit 127 is checked apart. Anchored to the
# start of a line and to the program's name, so a test that prints "cannot open display" does not match.
COMMAND_MISSING = re.compile(r"^(?:(?:ba|da|z)?sh|python[\d.]*)\b[^\n]*?: (?:cannot open |can't open file|[^\n]*command not found)",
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


def _command_level(r: dict) -> bool:
    """The run failed because the command itself could not start: exit 127, or the shell or python could not open
    the script or program it was told to run. A test that runs and misses its own fixture is not this."""
    return r.get("exit_code") == 127 or bool(COMMAND_MISSING.search(r.get("log_tail", "")))


def missing_in_branch(results: list[dict]) -> bool:
    """Every failed run is command-level: main's test command in a branch cut before the command existed.
    One failure of another kind (a test failing for its own reason, or an eval) means no hint."""
    failed = [r for r in results if r["outcome"] != "pass"]
    return bool(failed) and all(_command_level(r) for r in failed)
