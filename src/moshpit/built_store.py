"""The store of "What's built": the lines a reader read off main, and the words a person adds about them.

One row per line, append-only: nothing here updates or deletes a row. A person's correction is a new row whose
`corrects` names the line it replaces in the view; the named row stays for the record. Ids are L-1, L-2, ... per
project, counted from the rows, so they do not repeat.

A reader's text and area come from a model and lose their keys, passwords, home folders and the queries of full
URLs (`clean`, which keeps routes and paths) before they are stored; a person's words are stored as written.

No commit and no write lock here: the caller holds them, as in flow/rounds.py.
"""

import sqlite3

from moshpit.db import now
from moshpit.privacy import cut_queries, hide_secrets


def clean(text: str) -> str:
    """Text of the project as the page keeps and shows it: no key, password, home folder or query of a full URL."""
    return cut_queries(hide_secrets(text))


def add_line(conn: sqlite3.Connection, project_id: str, area: str, text: str, author: str,
             commit_sha: str, corrects: str | None = None) -> dict:
    """Store one line of "What's built" and return it as a dict.

    ValueError when `corrects` names a line that is not in this project, is in another area than `area`, is a
    person's line and the caller is a reader, or is already corrected; the table refuses an unknown `author`.
    A reader's text and area are scrubbed (clean), a person's words are stored as written."""
    if author == "reader":
        text = clean(text)
        area = clean(area)
    if corrects is not None:
        target = conn.execute("SELECT area, author FROM built_line WHERE project_id = ? AND id = ?",
                              (project_id, corrects)).fetchone()
        if target is None:
            raise ValueError(f"no line {corrects} in this project")
        if target["area"] != area:
            raise ValueError(f"line {corrects} is in area {target['area']}, not {area}")
        if author == "reader" and target["author"] == "person":
            raise ValueError(f"a reader cannot correct a person's line {corrects}")
        corrected_by = conn.execute("SELECT 1 FROM built_line WHERE project_id = ? AND corrects = ?",
                                    (project_id, corrects)).fetchone()
        if corrected_by is not None:
            raise ValueError(f"line {corrects} is already corrected")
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
    appear, the lines in the order they were stored. A line that another line corrects is left out; its row
    stays. A correction is shown where the line it names stood, so it moves neither its area nor the lines
    around it; a chain of corrections is shown where the first line of the chain stood."""
    rows = conn.execute("SELECT id, area, text, author, commit_sha, corrects, created_at FROM built_line"
                        " WHERE project_id = ? ORDER BY rowid", (project_id,)).fetchall()
    by_id = {row["id"]: row for row in rows}
    corrected = {row["corrects"] for row in rows if row["corrects"]}
    position = {row["id"]: at for at, row in enumerate(rows)}

    def stood_at(row: sqlite3.Row) -> int:
        """Where a row is shown: the place of the first line of its chain of corrections, or its own."""
        while row["corrects"] is not None and row["corrects"] in by_id:
            row = by_id[row["corrects"]]
        return position[row["id"]]

    groups: list[dict] = []
    seen: dict[str, list[dict]] = {}
    shown = sorted((row for row in rows if row["id"] not in corrected), key=stood_at)
    for row in shown:
        if row["area"] not in seen:
            seen[row["area"]] = []
            groups.append({"area": row["area"], "lines": seen[row["area"]]})
        seen[row["area"]].append(dict(row))
    return groups


def correct(conn: sqlite3.Connection, project_id: str, line_id: str, text: str) -> dict:
    """Store a person's correction of a line: a new row, author 'person', whose `corrects` names `line_id`, in the
    area and on the commit of that line. The named line stays. ValueError when the project has no such line or the
    line is already corrected."""
    target = conn.execute("SELECT area, commit_sha FROM built_line WHERE project_id = ? AND id = ?",
                          (project_id, line_id)).fetchone()
    if target is None:
        raise ValueError(f"no line {line_id} in this project")
    return add_line(conn, project_id, target["area"], text, "person", target["commit_sha"], corrects=line_id)

def offer(conn: sqlite3.Connection, project_id: str, area: str, line_id: str, text: str,
          commit_sha: str) -> bool | None:
    """A reader says that line `line_id` should now read `text`. None when no person's line is meant; add_line then
    stores or refuses the reader's line. Else a person wrote that line, or has corrected it since: nothing of the page
    changes and an older open offer is closed. True when the text now waits beside the person's line; False when it is
    the line's own text or one the person declined, and no offer is open then."""
    head = conn.execute("SELECT id, area, text, author FROM built_line WHERE project_id = ? AND id = ?",
                        (project_id, line_id)).fetchone()
    if head is None or head["area"] != clean(area):
        return None
    while later := conn.execute("SELECT id, area, text, author FROM built_line WHERE project_id = ? AND corrects = ?",
                                (project_id, head["id"])).fetchone():
        head = later
    if head["author"] != "person":
        return None
    text = clean(text)
    declined = conn.execute("SELECT 1 FROM built_offer WHERE project_id = ? AND line_id = ? AND text = ?"
                            " AND state = 'kept'", (project_id, head["id"], text)).fetchone()
    conn.execute("UPDATE built_offer SET state = 'replaced' WHERE project_id = ? AND line_id = ? AND state = 'open'",
                 (project_id, head["id"]))
    stored = text != head["text"] and not declined
    if stored:
        conn.execute("INSERT INTO built_offer (project_id, line_id, text, commit_sha, state, created_at)"
                     " VALUES (?, ?, ?, ?, 'open', ?)", (project_id, head["id"], text, commit_sha, now()))
    return stored


def offers(conn: sqlite3.Connection, project_id: str) -> dict[str, dict]:
    """The open offers by the line they stand beside. An offer for a line that was corrected since is not one."""
    rows = conn.execute("SELECT o.id, o.line_id, o.text, o.commit_sha FROM built_offer o WHERE o.project_id = ?"
                        " AND o.state = 'open' AND NOT EXISTS (SELECT 1 FROM built_line l WHERE"
                        " l.project_id = o.project_id AND l.corrects = o.line_id)", (project_id,)).fetchall()
    return {r["line_id"]: {"id": r["id"], "text": r["text"], "commit": r["commit_sha"]} for r in rows}


def decide(conn: sqlite3.Connection, project_id: str, offer_id: int, take: bool) -> str | None:
    """A person takes the offered text, which then is their line, or keeps theirs. The id of the line the offer
    stood beside; None when the offer is not open any more or its line has changed, and nothing is written then."""
    line_id = next((line for line, o in offers(conn, project_id).items() if o["id"] == offer_id), None)
    if line_id is None:
        return None
    if take:
        row = conn.execute("SELECT o.text, o.commit_sha, l.area FROM built_offer o JOIN built_line l ON"
                           " l.project_id = o.project_id AND l.id = o.line_id WHERE o.id = ?", (offer_id,)).fetchone()
        add_line(conn, project_id, row["area"], row["text"], "person", row["commit_sha"], corrects=line_id)
    conn.execute("UPDATE built_offer SET state = ? WHERE id = ?", ("taken" if take else "kept", offer_id))
    return line_id
