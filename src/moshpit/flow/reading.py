"""The first reading of a project, as stored: its areas, the run that reads each one and what that run reported.

After the areas, one run joins them into the page's sections and then a fresh one checks the page (STEPS). They are
stored as two more rows of `reading_area`, numbered below 0, with no files: stop, cost limit, restart and the end of
a run are the ones of an area.

A report is the words of a model that read text anybody may have written. Its form is checked (reader.check_report,
reader.check_page), every file it names must be a file of the run's copy, and its text is scrubbed before it is stored. How many files a
run opened is counted from the run's own tool calls, never taken from the report.

Only `take_report` commits. The other functions write in the caller's transaction."""

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from moshpit import built_store, db, reader
from moshpit.privacy import safe_text

NO_READING = "no reading is waiting for this report"
STEPS = {"join": -1, "check": -2}  # the runs after the areas, in this order, and their numbers


def new_reading(conn: sqlite3.Connection, project_id: str, commit: str, limit_usd: float,
                areas: list[tuple[str, list[str], str]]) -> None:
    """A running reading of `commit`. `areas`: (name, files, 'waiting' or 'not_read'), numbered from 0."""
    conn.execute("INSERT INTO reading (project_id, commit_sha, limit_usd_micro, state, created_at)"
                 " VALUES (?,?,?,'running',?)", (project_id, commit, round(limit_usd * 1e6), db.now()))
    conn.executemany("INSERT INTO reading_area (project_id, n, name, files, state) VALUES (?,?,?,?,?)",
                     [(project_id, n, name, json.dumps(files), state) for n, (name, files, state) in enumerate(areas)])


def assign(conn: sqlite3.Connection, project_id: str, n: int, run_id: str) -> None:
    """Give area `n` to a run. Every run of a reading is kept, so that its cost still counts when the area is read
    again."""
    conn.execute("UPDATE reading_area SET state = 'reading', run_id = ?, opened = 0 WHERE project_id = ? AND n = ?",
                 (run_id, project_id, n))
    conn.execute("INSERT INTO reading_run (project_id, run_id, n) VALUES (?,?,?)", (project_id, run_id, n))


def areas(conn: sqlite3.Connection, project_id: str, steps: bool = False) -> list[dict]:
    """The areas of the reading, with `steps` also the rows of the join and check runs."""
    return [{**dict(r), "files": json.loads(r["files"])} for r in conn.execute(
        "SELECT n, name, files, state, run_id, summary, opened FROM reading_area WHERE project_id = ? AND n >= ?"
        " ORDER BY n", (project_id, min(STEPS.values()) if steps else 0))]


def next_step(conn: sqlite3.Connection, project_id: str) -> str | None:
    """Called when no area waits or is read: put the next of the join and check runs to 'waiting' and give its name.
    None when nothing is left: no area was read, both ran, or one of them did not end with a report."""
    state = {a["n"]: a["state"] for a in areas(conn, project_id, steps=True)}
    if "read" not in (s for n, s in state.items() if n >= 0):
        return None
    for name, n in STEPS.items():
        if n not in state:
            conn.execute("INSERT INTO reading_area (project_id, n, name, files, state) VALUES (?,?,?,'[]','waiting')",
                         (project_id, n, name))
            return name
        if state[n] != "read":
            return None
    return None


def spent_usd(conn: sqlite3.Connection, project_id: str) -> float:
    """The estimated cost of every run of the reading so far."""
    row = conn.execute("SELECT COALESCE(SUM(u.cost_estimate_usd_micro), 0) AS n FROM usage_record u"
                       " JOIN reading_run r ON r.project_id = u.project_id AND r.run_id = u.run_id"
                       " WHERE u.project_id = ?", (project_id,)).fetchone()
    return row["n"] / 1e6


def take_report(conn: sqlite3.Connection, project_id: str, run_id: str, report: Any, folder: Path | str) -> None:
    """Store the report of the run that reads an area, in the copy `folder`, or that joins or checks the page.
    ValueError, which never repeats the report's words, when its form is wrong, when it names a file that is not in
    the copy or a page line that it may not replace, or when nothing waits for this run; nothing is stored then."""
    db.begin_write(conn)
    try:
        area = conn.execute("SELECT a.n, a.name, r.commit_sha FROM reading_area a JOIN reading r USING (project_id)"
                            " WHERE a.project_id = ? AND a.run_id = ? AND a.state = 'reading' AND r.state = 'running'",
                            (project_id, run_id)).fetchone()
        if area is None:
            raise ValueError(NO_READING)
        summary = None
        if area["n"] < 0:
            for line in reader.check_page(report):  # the store refuses a line of another section or of a person
                built_store.add_line(conn, project_id, line["section"], line["text"], "reader", area["commit_sha"],
                                     line["replaces"])
        else:
            report = reader.check_report(report)
            # the copy holds plain files and folders only, and a checked path has no "..": what is there is inside it.
            # os.path.isfile, unlike Path.is_file, is False and not an error for a name too long to be a file
            if not all(os.path.isfile(os.path.join(folder, f)) for line in report["lines"] for f in line["files"]):
                raise ValueError("a file you name is not in your copy: name only files that you can open")
            for line in report["lines"]:
                built_store.add_line(conn, project_id, area["name"], line["text"], "reader", area["commit_sha"])
            summary = safe_text(report["summary"], secrets=True)
        conn.execute("UPDATE reading_area SET state = 'read', summary = ? WHERE project_id = ? AND n = ?",
                     (summary, project_id, area["n"]))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def count_opened(conn: sqlite3.Connection, project_id: str, run_id: str, folder: Path | str) -> None:
    """Store how many files of its area the run opened: the ones its Read calls got back. A search is not an opened
    file, and neither is a Read that failed."""
    area = conn.execute("SELECT n, files FROM reading_area WHERE project_id = ? AND run_id = ?",
                        (project_id, run_id)).fetchone()
    if area is None:
        return
    calls: dict[str, str] = {}
    read: set[str] = set()
    for row in conn.execute("SELECT kind, payload FROM run_event WHERE project_id = ? AND run_id = ?"
                            " AND kind IN ('tool_call', 'tool_result') ORDER BY seq", (project_id, run_id)):
        event = json.loads(row["payload"])
        if row["kind"] == "tool_result":
            if event.get("ok") and event.get("id") in calls:
                read.add(calls[event["id"]])
            continue
        path = (event.get("input") or {}).get("file_path")
        if event.get("name") == "Read" and isinstance(path, str):
            calls[event.get("id")] = os.path.relpath(os.path.join(folder, path), folder)
    conn.execute("UPDATE reading_area SET opened = ? WHERE project_id = ? AND n = ?",
                 (len(read.intersection(json.loads(area["files"]))), project_id, area["n"]))
