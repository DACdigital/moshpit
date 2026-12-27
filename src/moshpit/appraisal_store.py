"""Stored reviews of the crew: their rows, the one report a writer run may send, and what a screen reads.

A review is running, done, too_few or failed. It is done when a report that passes the checks was stored: the run's
own end says nothing (a failed turn also ends as completed). Each proposal is a row, so it can be decided later.
The stored evidence is the excerpt the writer saw, cleaned; the report is checked against it.
"""

import json
import sqlite3
from typing import Any

from moshpit import appraisal_report, db

DECIDED = ("open", "accepted", "rejected")


def wrote(c: sqlite3.Connection, pid: str, run_id: str) -> bool:
    """True when this run wrote, or should have written, a review."""
    return c.execute("SELECT 1 FROM appraisal WHERE project_id = ? AND run_id = ?", (pid, run_id)).fetchone() is not None


def running(c: sqlite3.Connection, pid: str) -> list[sqlite3.Row]:
    return c.execute("SELECT id, run_id FROM appraisal WHERE project_id = ? AND state = 'running'", (pid,)).fetchall()


def add(c: sqlite3.Connection, pid: str, subject: str, period: str, since: int | None, until: int, state: str,
        started_by: str, numbers: dict, evidence: dict | None = None) -> str:
    aid = f"RV-{db.next_id(c, pid, 'appraisal')}"
    now = db.now()
    c.execute("INSERT INTO appraisal (project_id, id, uid, subject, period, since, until, state, started_by, numbers,"
              " evidence, created_at, ended_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (pid, aid, db.new_uid(), subject, period, since, until, state, started_by, json.dumps(numbers),
               json.dumps(evidence or {"entries": [], "agents": []}), now, None if state == "running" else now))
    return aid


def end(c: sqlite3.Connection, pid: str, aid: str, state: str) -> None:
    """Only a running review ends: a report that came first stays."""
    c.execute("UPDATE appraisal SET state = ?, ended_at = ? WHERE project_id = ? AND id = ? AND state = 'running'",
              (state, db.now(), pid, aid))


def set_run(c: sqlite3.Connection, pid: str, aid: str, run_id: str) -> None:
    c.execute("UPDATE appraisal SET run_id = ? WHERE project_id = ? AND id = ?", (run_id, pid, aid))


def sweep(c: sqlite3.Connection) -> None:
    """At the start of the server: no run is live, so no review is being written."""
    c.execute("UPDATE appraisal SET state = 'failed', ended_at = ? WHERE state = 'running'", (db.now(),))
    c.commit()


def take_report(c: sqlite3.Connection, pid: str, run_id: str, report: Any) -> None:
    """The writer's report for the review that waits for this run. ValueError says what to correct, or that no review
    waits: the first report that passes is the only one. Commits."""
    db.begin_write(c)
    try:
        # run_id is not yet stored while the run is starting; only one review runs in a project
        row = c.execute("SELECT * FROM appraisal WHERE project_id = ? AND state = 'running' AND (run_id = ? OR run_id"
                        " IS NULL)", (pid, run_id)).fetchone()
        if not row:
            raise ValueError("no review is waiting for this run")
        stored = json.loads(row["evidence"])
        crew = row["subject"] == "crew"
        handed = appraisal_report.Handed("", {e["id"]: e for e in stored["entries"]}, frozenset(stored["agents"]), crew)
        checked = appraisal_report.check_report(report, handed)
        figures = json.loads(row["numbers"])["now"]["agents"]
        for section in ("problems", "great"):
            for n, item in enumerate(checked[section]):
                if p := item.pop("proposal"):
                    agent = p.get("agent", item["agent"])  # a great thing's proposal names whom it changes
                    value = figures.get(agent, {}).get(p.get("target"))
                    c.execute("INSERT INTO appraisal_proposal (project_id, appraisal_id, section, item, agent, kind,"
                              " text, line, reason, target, target_value, state) VALUES (?,?,?,?,?,?,?,?,?,?,?,'open')",
                              (pid, row["id"], section, n, agent, p["kind"], p.get("text"), p.get("line"),
                               p["reason"], p.get("target"), value))
        c.execute("UPDATE appraisal SET report = ?, run_id = ? WHERE project_id = ? AND id = ?",
                  (json.dumps(checked), run_id, pid, row["id"]))
        end(c, pid, row["id"], "done")
        c.commit()
    except BaseException:
        c.rollback()
        raise


def _proposals(c: sqlite3.Connection, pid: str, aid: str) -> list[dict]:
    return [dict(r) for r in c.execute("SELECT section, item, agent, kind, text, line, reason, target, target_value,"
                                       " state FROM appraisal_proposal WHERE project_id = ? AND appraisal_id = ?"
                                       " ORDER BY section, item", (pid, aid))]


def _head(row: sqlite3.Row) -> dict:
    return {k: row[k] for k in ("id", "subject", "period", "since", "until", "state", "run_id", "started_by",
                                "created_at", "ended_at")}


def get(c: sqlite3.Connection, pid: str, aid: str) -> dict | None:
    row = c.execute("SELECT * FROM appraisal WHERE project_id = ? AND id = ?", (pid, aid)).fetchone()
    if not row:
        return None
    report = json.loads(row["report"]) if row["report"] else None
    if report:
        for p in _proposals(c, pid, aid):
            report[p.pop("section")][p.pop("item")]["proposal"] = p
    return {**_head(row), "numbers": json.loads(row["numbers"]), "report": report,
            "evidence": json.loads(row["evidence"])["entries"]}


def history(c: sqlite3.Connection, pid: str) -> list[dict]:
    """Newest first."""
    out = []
    for row in c.execute("SELECT * FROM appraisal WHERE project_id = ? ORDER BY rowid DESC", (pid,)).fetchall():
        report = json.loads(row["report"]) if row["report"] else {}
        states = [p["state"] for p in _proposals(c, pid, row["id"]) if p["kind"] != "none"]
        out.append({**_head(row), "summary": report.get("summary"), "mvp": report.get("mvp"),
                    **{s: states.count(s) for s in DECIDED}})
    return out
