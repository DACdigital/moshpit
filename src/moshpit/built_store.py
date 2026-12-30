"""The store of "What's built": the lines a reader read off main, and the words a person adds about them.

One row per line, append-only: nothing here updates or deletes a row. A person's correction is a new row whose
`corrects` names the line it replaces in the view; the named row stays for the record. Ids are L-1, L-2, ... per
project, counted from the rows, so they do not repeat.

A reader's text comes from a model and is scrubbed with `privacy.safe_text` (secrets on) before it is stored;
a person's words are stored as written.

No commit and no write lock here: the caller holds them, as in flow/rounds.py.
"""

import sqlite3

from moshpit.db import now
from moshpit.privacy import safe_text


def add_line(conn: sqlite3.Connection, project_id: str, area: str, text: str, author: str,
             commit_sha: str, corrects: str | None = None) -> dict:
    """Store one line of "What's built" and return it as a dict.

    ValueError when `corrects` names a line that is not in this project or is in another area than `area`; the
    table refuses an unknown `author`. A reader's text is scrubbed (safe_text with secrets on), a person's is
    stored as written."""
    if author == "reader":
        text = safe_text(text, secrets=True)
    if corrects is not None:
        target = conn.execute("SELECT area FROM built_line WHERE project_id = ? AND id = ?",
                              (project_id, corrects)).fetchone()
        if target is None:
            raise ValueError(f"no line {corrects} in this project")
        if target["area"] != area:
            raise ValueError(f"line {corrects} is in area {target['area']}, not {area}")
    count = conn.execute("SELECT COUNT(*) AS n FROM built_line WHERE project_id = ?",
                         (project_id,)).fetchone()["n"]
    line = {"id": f"L-{count + 1}", "area": area, "text": text, "author": author,
            "commit_sha": commit_sha, "corrects": corrects, "created_at": now()}
    conn.execute("INSERT INTO built_line (project_id, id, area, text, author, commit_sha, corrects, created_at)"
                 " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 (project_id, line["id"], area, text, author, commit_sha, corrects, line["created_at"]))
    return line


def lines(conn: sqlite3.Connection, project_id: str) -> list[dict]:
    """The lines of a project as the view shows them: one group per area, the areas in the order they first
    appear, the lines in the order they were stored. A line that another line corrects is left out; its row stays."""
    rows = conn.execute("SELECT id, area, text, author, commit_sha, corrects, created_at FROM built_line"
                        " WHERE project_id = ? ORDER BY rowid", (project_id,)).fetchall()
    corrected = {row["corrects"] for row in rows if row["corrects"]}
    groups: list[dict] = []
    seen: dict[str, list[dict]] = {}
    for row in rows:
        if row["id"] in corrected:
            continue
        if row["area"] not in seen:
            seen[row["area"]] = []
            groups.append({"area": row["area"], "lines": seen[row["area"]]})
        seen[row["area"]].append(dict(row))
    return groups


def correct(conn: sqlite3.Connection, project_id: str, line_id: str, text: str) -> dict:
    """Store a person's correction of a line: a new row, author 'person', whose `corrects` names `line_id`, in the
    area and on the commit of that line. The named line stays. ValueError when the project has no such line."""
    target = conn.execute("SELECT area, commit_sha FROM built_line WHERE project_id = ? AND id = ?",
                          (project_id, line_id)).fetchone()
    if target is None:
        raise ValueError(f"no line {line_id} in this project")
    return add_line(conn, project_id, target["area"], text, "person", target["commit_sha"], corrects=line_id)