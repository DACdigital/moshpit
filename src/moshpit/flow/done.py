"""What the home page shows when the Build work is all done: what was built, what the lead decided, how to try it."""

import shlex
import sqlite3

from moshpit import commands
from moshpit.flow import mobilecheck, po

PORT = 8000  # in the command a person copies; moshpit itself serves on 8765
SIGNING_NOTE = "Signing the {} gate: notes and picks"  # moshpit's own entry for a note given at a signature
PHASES = ("discovery", "design")


def summary(conn: sqlite3.Connection, project: dict) -> dict | None:
    """None unless at least one task is done and none is open."""
    pid = project["id"]
    rows = [dict(r) for r in conn.execute("SELECT id, title, status, pr_number, pr_url FROM task WHERE project_id = ?"
                                          " AND status != 'cancelled' ORDER BY rowid", (pid,))]
    if not rows or any(r["status"] != "done" for r in rows):
        return None
    return {"tasks": [{k: r[k] for k in ("id", "title", "pr_number", "pr_url")} for r in rows],
            "decisions": _decisions(project["repo_path"]), "signed": _signed(conn, pid), "try_it": _try_it(conn, project)}


def _decisions(repo: str) -> list[dict]:
    """The lead's answers that still hold, newest first as the file has them."""
    notes = {SIGNING_NOTE.format(p) for p in ("discovery", "design", "build")}
    return [{k: d[k] for k in ("id", "question", "answer")} for d in po._readable_decisions(repo)
            if d["lead"] and not d["replaced_by"] and not (d["asked_by"] == "moshpit" and d["question"] in notes)]


def _signed(conn: sqlite3.Connection, pid: str) -> list[str]:
    """The phases whose newest signature is the lead's."""
    by = {r["phase"]: r["decider_kind"] for r in conn.execute(
        "SELECT json_extract(payload, '$.phase_id') AS phase, decider_kind FROM approval WHERE project_id = ?"
        " AND gate = 'phase' AND status = 'approved' ORDER BY rowid", (pid,))}
    return [p.capitalize() for p in PHASES if by.get(p) == "lead"]


def _try_it(conn: sqlite3.Connection, project: dict) -> dict | None:
    """The start command a person accepted, to copy: moshpit starts nothing here. {port} gets PORT; a command with
    anything else to fill in is not shown."""
    argv = commands.get(conn, project["id"], "mobile_start")
    if not argv:
        return None
    try:
        filled = commands.substitute(argv, {"port": str(PORT)})
    except commands.CommandError:
        return None
    return {"command": shlex.join(filled), "address": mobilecheck.address(project, PORT) if filled != argv else None,
            "folder": project["repo_path"]}
