"""Which replan is running, read from the database: no state in memory, so it ends when the planner run ends and a
restart does not lose it.

A replan is "running" while the planner run that `moshpit_replan` started is queued or running, and its proposal is
approved and not yet applied. The run is recorded in the audit log (`replan run`) once it has started; a replan
whose planner could not start leaves no such row and blocks nothing."""

import json
import re
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime

from moshpit.flow import advisor, po
from moshpit.gates import approvals

START_LIMIT_S = 300  # a `started replan` row counts as live for 5 minutes: a start that dies silently must not block for good

STARTED = "started replan"
ACTION = "replan run"
NOT_STARTED = "replan not started"
ASKED = "asked for a replan"  # for a person's answer: kept for the planner, see `for_answers`
GIVEN = "gave planner the notes"
ASKS = 2  # for one answer: the second only after a planner that wrote no plan
AT_WORK, ENDED = "at work", "ended"
LOOKBACK = 20  # the newest replan rows; older ones are long over


def named_items(conn: sqlite3.Connection, pid: str, note: str) -> list[str]:
    """The roadmap items the lead's note names. A note that names none leaves every item open to change."""
    ids = [r["id"] for r in conn.execute("SELECT id FROM roadmap_item WHERE project_id = ? ORDER BY rowid", (pid,))]
    hit = [i for i in ids if re.search(rf"(?<![\w-]){re.escape(i)}(?![\w-])", note or "")]
    return hit or ids


def alive(conn: sqlite3.Connection, pid: str, run_id: str | None, coming: Mapping[str, str | None]) -> bool:
    """Is the run, or one that goes on from it by a handoff or a resume, still at work? `coming` is what the run
    manager holds without a running row: {run id: the run it goes on from, or None}."""
    line, new = {run_id}, {run_id}
    while new:
        marks = ",".join("?" * len(new))
        found = {r[0] for r in conn.execute(f"SELECT id FROM run WHERE project_id = ? AND (handoff_from IN ({marks})"
                                            f" OR resumed_from IN ({marks}))", (pid, *new, *new))}
        found |= {later for later, before in coming.items() if before in new}
        new = found - line
        line |= new
    marks = ",".join("?" * len(line))
    return bool(line & set(coming)) or conn.execute(
        f"SELECT 1 FROM run WHERE project_id = ? AND status = 'running' AND id IN ({marks})", (pid, *line)).fetchone() is not None


def running(conn: sqlite3.Connection, pid: str, coming: Mapping[str, str | None] | None = None) -> dict | None:
    """{"proposal", "run_id", "agent_id", "items"} of the replan that is running now, or None (see `alive`)."""
    rows = conn.execute("SELECT object_id, detail FROM audit_event WHERE project_id = ? AND action = ?"
                        " ORDER BY id DESC LIMIT ?", (pid, ACTION, LOOKBACK)).fetchall()
    for r in rows:
        aid, d = r["object_id"], json.loads(r["detail"] or "{}")
        appr = conn.execute("SELECT status FROM approval WHERE project_id = ? AND id = ?", (pid, aid)).fetchone()
        if not appr or appr["status"] != "approved" or advisor.applied(conn, pid, aid):
            continue
        if alive(conn, pid, d.get("run_id"), coming or {}):
            return {"proposal": aid, "run_id": d.get("run_id"), "agent_id": d.get("agent_id"),
                    "items": d.get("items") or []}
    return None


def answer_head(aid: str, did: str) -> str:
    """The first line of the kept planner note for an answer; it finds the note again."""
    return f"A person's answer to {aid} ({did}) changes the plan."


def asks(conn: sqlite3.Connection, pid: str, did: str) -> int:
    return conn.execute("SELECT COUNT(*) FROM audit_event WHERE project_id = ? AND action = ? AND"
                        " json_extract(detail, '$.decision') = ?", (pid, ASKED, did)).fetchone()[0]


def answers(conn: sqlite3.Connection, project: dict, a: dict) -> list[dict]:
    """The answers of the gate `a` as they stand, from the database: one per question that has a decision. Each is
    {"decision", "question", "answer", "note", "person", "repeated", "source", "at", "file"}; `at` is the audit row that
    recorded the answer that stands, `file` says its text is read from the decisions file. An equal answer without a note changes
    nothing, so `decision` is the last one that differed. `source`: a person gave it, and it differs from what the crew
    worked with until then. `repeated`: a person said again what stood."""
    rows = conn.execute("SELECT id, object_id, detail FROM audit_event WHERE project_id = ? AND action = 'recorded decision'"
                        " AND json_extract(detail, '$.approval') = ? ORDER BY id", (project["id"], a["id"])).fetchall()
    first = {json.loads(r["detail"]).get("pair", n): (r["object_id"], r["id"]) for n, r in enumerate(rows)}
    out = []
    for n, (question, answer) in enumerate(po.answer_pairs(a)):
        if n not in first:
            continue
        did, at = first[n]
        now = {"id": did, "at": at, "answer": answer, "note": a["decision_note"],
               "person": a["decider_kind"] == "human" and a["status"] == "answered"}
        before = str(a["payload"].get("suggested_answer") or a["payload"].get("recommendation") or "")
        repeated = False
        for step in po.chain(conn, project, did):
            if po.plain(step["answer"]) == po.plain(now["answer"]) and not step["note"]:
                repeated = repeated or step["person"]
                continue
            before, now = now["answer"], step
        out.append({"at": now["at"], "file": now.get("file", False), "decision": now["id"], "question": question, "answer": now["answer"], "note": now["note"],
                    "person": now["person"], "repeated": repeated,
                    "source": now["person"] and bool(now["note"] or po.plain(now["answer"]) != po.plain(before))})
    return out


def newest_id(found: list[dict]) -> str:
    return max((x["decision"] for x in found), key=lambda d: int(d[2:]))


def _replaced(conn: sqlite3.Connection, pid: str, aid: str, asked: list[str]) -> bool:
    """A newer answer that differs stands for one of the decisions a replan was asked for."""
    project = dict(conn.execute("SELECT * FROM project WHERE id = ?", (pid,)).fetchone())
    a = approvals.get(conn, pid, aid)
    return [x["decision"] for x in answers(conn, project, a)] != asked


def replaced_note(conn: sqlite3.Connection, pid: str, text: str) -> bool:
    """`text` is a planner note about a person's answer, and a newer answer replaced that one."""
    head = re.match(r"A person's answer to (\S+) \((D-\d+)\) changes the plan\.", text)
    if not head:
        return False
    aid, did = head.groups()
    row = conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND action = ? AND object_id = ? AND"
                       " json_extract(detail, '$.decision') = ? ORDER BY id DESC LIMIT 1", (pid, ASKED, aid, did)).fetchone()
    return _replaced(conn, pid, aid, json.loads(row["detail"])["decisions"])


def answer_hold(conn: sqlite3.Connection, pid: str, item_id: str | None) -> str | None:
    """Why no task of this item starts: a replan for a person's answer has no new plan yet."""
    for x in for_answers(conn, pid):
        if item_id in x["items"]:
            return f"its item is being replanned for {x['approval']}" + (
                ": the planner ended without a plan" if x["state"] == ENDED else "")
    return None


def for_answers(conn: sqlite3.Connection, pid: str) -> list[dict]:
    """The replans for a person's answer that have no new plan yet: {"approval", "decision", "note", "items", "state"}.
    AT_WORK while the note waits for a planner or its planner runs, ENDED when that planner wrote no plan. An ENDED one
    is left out once a newer answer replaced its decision. `again`: this is the second replan for the answer."""
    out: dict[str, dict] = {}
    for r in conn.execute("SELECT id, object_id, detail FROM audit_event WHERE project_id = ? AND action = ? ORDER BY id",
                          (pid, ASKED)).fetchall():
        d = json.loads(r["detail"])
        out.pop(d["decision"], None)  # the newest ask counts
        head = answer_head(r["object_id"], d["decision"])
        state, given = AT_WORK, None
        # a note that waits for a build (`planner_item_note`) holds its item itself and is not on its way yet
        waiting = conn.execute("SELECT 1 FROM held_step WHERE project_id = ? AND step = 'planner_note' AND"
                               " substr(json_extract(args, '$[1]'), 1, ?) = ?", (pid, len(head), head)).fetchone()
        if not waiting:
            given = conn.execute(
                "SELECT (SELECT status FROM run WHERE project_id = e.project_id AND id = e.object_id) status, EXISTS (SELECT 1"
                " FROM audit_event w WHERE w.project_id = e.project_id AND w.action = 'wrote plan' AND w.id >"
                " json_extract(e.detail, '$.since')) planned FROM audit_event e WHERE project_id = ? AND action = ? AND id > ?"
                " AND EXISTS (SELECT 1 FROM json_each(e.detail, '$.notes') WHERE value = ?) ORDER BY id DESC LIMIT 1",
                (pid, GIVEN, r["id"], head)).fetchone()
            if given and given["planned"]:
                continue
            if given and given["status"] != "running":
                state = ENDED
        # also when its note was dropped before a planner had it: nothing else would end the hold
        if (state == ENDED or not (waiting or given)) and _replaced(conn, pid, r["object_id"], d["decisions"]):
            continue  # the note is out of date; the lead can replan for the newer answer
        out[d["decision"]] = {"approval": r["object_id"], "decision": d["decision"], "note": d["note"], "items": d["items"],
                              "state": state, "again": asks(conn, pid, d["decision"]) > 1}
    return list(out.values())


def starting(conn: sqlite3.Connection, pid: str, agent_id: str) -> str | None:
    """The proposal id of a replan whose planner `agent_id` is being started: the lead began it and no `replan run` or
    `replan not started` row follows. The planner may call a tool before moshpit has written its run row.
    The window is for the planner named in the `started replan` row, and lasts START_LIMIT_S at most."""
    rows = conn.execute("SELECT id, action, object_id, detail, ts FROM audit_event WHERE project_id = ?"
                        " AND action IN (?,?,?) ORDER BY id DESC LIMIT ?",
                        (pid, STARTED, ACTION, NOT_STARTED, LOOKBACK)).fetchall()
    closed: set[str] = set()
    for r in rows:
        if r["action"] != STARTED:
            closed.add(r["object_id"])
            continue
        aid = r["object_id"]
        if json.loads(r["detail"] or "{}").get("planner") != agent_id:  # no planner named: fail closed
            continue
        if (datetime.now(UTC) - datetime.fromisoformat(r["ts"])).total_seconds() > START_LIMIT_S:
            continue
        appr = conn.execute("SELECT status FROM approval WHERE project_id = ? AND id = ?", (pid, aid)).fetchone()
        if aid not in closed and appr and appr["status"] == "approved" and not advisor.applied(conn, pid, aid):
            return aid
    return None
