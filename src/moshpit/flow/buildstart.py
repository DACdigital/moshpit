"""Build needs a test_command: the words for the card and the notices, and the role that can write the setting."""

import sqlite3

from moshpit.flow.plan import DEFAULT_ROLE, NOT_BUILDERS

FIX = "Set test_command in project.yaml"
REBASE = "rebase the task branch on main"
MISSING_FILE = ("No such file", "can't open file", "cannot open")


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


def missing_in_branch(results: list[dict]) -> bool:
    """A failed run whose command could not find a file: main's test command in a branch cut before it existed."""
    return any(r["outcome"] != "pass" and (r.get("exit_code") == 127 or any(m in r.get("log_tail", "") for m in MISSING_FILE))
               for r in results)
