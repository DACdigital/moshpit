"""What the page of an attached folder shows of its first reading, and what a person's start needs before the readers
(flow/readers.py) run.

A reading is stored with a project, and an attached folder is none yet. The first start makes the project's rows from
moshpit's own template: no file is written into the folder and git writes nothing. Every other route then knows the
project; until the signature or "Skip reading" unsigned.py refuses what would write into the folder."""

import sqlite3
from pathlib import Path
from typing import Any

from moshpit import audit, built_store, stops
from moshpit.flow import reading
from moshpit.flow.areas import cut
from moshpit.flow.attach import commit_files
from moshpit.flow.codemap import shown
from moshpit.flow.readers import LIMIT_USD
from moshpit.privacy import safe_text
from moshpit.sync import sync_project
from moshpit.template import template_definition

WHOLE = "Whole project"  # the one area of a quick look
# US dollars at API prices, measured once and partly guessed: one reader, the check of the page, the join of the areas
PRICE_USD = {"reader": [0.52, 0.71], "check": [0.67, 0.89], "join": 0.3}


def area_names(repo: Path, commit: str) -> list[tuple[str, int]]:
    """(name, number of files) of each area of the commit, named as a reading names them."""
    return [(safe_text(shown(a["name"]), secrets=True), len(a["files"]))
            for a in cut(commit_files(repo, commit))["areas"]]


def view(conn: sqlite3.Connection, aid: str, areas_before: list[tuple[str, int]]) -> dict[str, Any]:
    """The reading of the folder as stored; before a start, the areas it would have. Reads only."""
    row = conn.execute("SELECT state, limit_usd_micro FROM reading WHERE project_id = ?", (aid,)).fetchone()
    if row is None:
        state, limit = None, LIMIT_USD
        areas = [{"name": name, "files": n, "state": None, "opened": 0} for name, n in areas_before]
    else:
        state, limit = row["state"], row["limit_usd_micro"] / 1e6
        areas = [{"name": a["name"], "files": len(a["files"]), "state": a["state"], "opened": a["opened"]}
                 for a in reading.areas(conn, aid)]
    return {"on": True, "state": state, "areas": areas, "cost_usd": reading.spent_usd(conn, aid), "limit_usd": limit,
            "stored": bool(built_store.lines(conn, aid)), "stopped": _stopped(conn, aid), "price_usd": PRICE_USD}


def _stopped(conn: sqlite3.Connection, aid: str) -> bool:
    """True when a person stopped the last start of the reading: its stop, Kill the amps or a stop of a reader's run
    while it went on. Read from what a person's stop records: a run that moshpit ends itself is stored as stopped too."""
    started = conn.execute("SELECT id, ts FROM audit_event WHERE project_id = ? AND action = 'started reading'"
                           " ORDER BY id DESC LIMIT 1", (aid,)).fetchone()
    if started is None:
        return False
    if conn.execute("SELECT 1 FROM audit_event WHERE project_id = ? AND action = 'stopped reading' AND id > ?",
                    (aid, started["id"])).fetchone():
        return True
    # a Kill while every reader still waited in the queue: readers were asked for and none of this start got a run
    if conn.execute(
            "SELECT 1 FROM start_stop WHERE project_id = ? AND scope = ? AND stopped_at >= ?"
            " AND EXISTS (SELECT 1 FROM reading_run WHERE project_id = ?)"
            " AND NOT EXISTS (SELECT 1 FROM reading_run x JOIN run r ON r.project_id = x.project_id AND r.id = x.run_id"
            " WHERE x.project_id = ? AND r.started_at >= ?)",
            (aid, stops.PROJECT, started["ts"], aid, aid, started["ts"])).fetchone():
        return True
    # a person's stop since that start, and a reader run that ended as stopped at or after it
    return conn.execute(
        "SELECT 1 FROM reading_run x JOIN run r ON r.project_id = x.project_id AND r.id = x.run_id JOIN"
        " (SELECT stopped_at AS at, NULL AS agent FROM start_stop WHERE project_id = ? AND scope = ? UNION ALL"
        " SELECT stopped_at, work FROM stop_work WHERE project_id = ?) s ON s.agent IS NULL OR s.agent = r.agent_id"
        " WHERE x.project_id = ? AND r.exit_reason = 'stopped' AND s.at >= ? AND s.at <= r.ended_at",
        (aid, stops.PROJECT, aid, aid, started["ts"])).fetchone() is not None


def make_project(conn: sqlite3.Connection, attach: sqlite3.Row, repo: Path, types: list[str] | None,
                 actor: str) -> None:
    """The rows of the project of an attached folder, in Build with no Discovery, as "Skip reading" leaves it."""
    definition = template_definition(attach["name"], attach["id"], attach["branch"], "build", types, attach["share"],
                                     attach["max_agents"])

    def mark(c: sqlite3.Connection, pid: str) -> None:
        c.execute("UPDATE phase SET status = 'done' WHERE project_id = ? AND id IN ('discovery', 'design')", (pid,))
        c.execute("UPDATE attach SET state = 'reading' WHERE id = ?", (attach["id"],))
        audit.record(c, pid, "made project to read it", "project", pid, {}, actor_id=actor)

    sync_project(conn, repo, actor_id=actor, definition=definition, then=mark)
