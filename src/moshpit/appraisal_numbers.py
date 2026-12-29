"""The numbers and the evidence a review of the crew is written from. Read only.

Definitions, for a period [since, until) in seconds since 1970; no `since`: everything, with no period before:
- A task belongs to its builder, task.agent_id. A done task belongs to the period in which it was marked done.
- tasks_done and median_task_seconds: those tasks, and the builder's agent time on each, also before the period.
  The median is over the tasks that have recorded time.
- review_rounds and first_pass: the tasks whose first review is in the period (see time_api).
- test_runs and test_fail_rate: results of the period, skipped ones left out. stuck: stuck gates raised in the period,
  without questions.
- merge_fails and stopped: failed merge checks and moves to stuck of the builder's tasks in the period. questions:
  those to a person raised in the period, and the seconds in which at least one that blocks its asker
  was open, up to the period's end.
- Task size is the number of paths a task owns; a task without any has none. The agents of one role are compared per
  size over the done tasks of the period, only those with MIN_PER_SIDE of them, and only when two or more have that.

The texts of the evidence are as their writers left them. Whoever shows them to an agent cleans and cuts them first.
"""

import json
import sqlite3
from statistics import median
from urllib.parse import quote

from moshpit import appraisal_writer, compare, run_time, time_api

SIZES = ("1", "2-3", "4+")
MIN_PER_SIDE = 3
SUGGEST_AFTER = 10  # done tasks since the last review that make the Reviews view suggest one


def _size(owns: str | None) -> str | None:
    n = len(json.loads(owns or "[]"))
    return None if not n else SIZES[0] if n == 1 else SIZES[1] if n <= 3 else SIZES[2]


def _within(ts: str, since: int, until: int) -> bool:
    return since <= run_time.seconds(ts) < until


def _tasks(c: sqlite3.Connection, pid: str) -> dict[str, sqlite3.Row]:
    """Every task that has a builder."""
    return {r["id"]: r for r in c.execute(
        "SELECT id, agent_id, owns, title FROM task WHERE project_id = ? AND agent_id IS NOT NULL ORDER BY id",
        (pid,))}


def _per_task(c: sqlite3.Connection, pid: str, tids: list[str], seconds: dict[str, int],
              since: int, until: int) -> dict:
    timed = [seconds[t] for t in tids if t in seconds]
    return {"tasks_done": len(tids), "median_task_seconds": median(timed) if timed else None,
            **time_api._reviews(c, pid, set(tids), since, until)}


def _moves(c: sqlite3.Connection, pid: str, tasks: dict[str, sqlite3.Row], since: int) -> list[tuple]:
    """(merge, uid, task id, at, detail) of each failed merge check and each time a task became stuck. A task parked
    by a question that was asked in the period is that question's stop, not a second one."""
    parked = {f"escalated {q['id']}" for q in _questions(c, pid) if run_time.seconds(q["created_at"]) >= since}
    found = []
    for r in c.execute("SELECT uid, action, object_id, detail, created_at FROM audit_event WHERE project_id = ? AND"
                       " object_type = 'task' AND action IN ('changed task status', 'merge check failed')"
                       " ORDER BY created_at, id", (pid,)):
        merge, detail = r["action"] == "merge check failed", json.loads(r["detail"] or "{}")
        if r["object_id"] in tasks and (merge or detail.get("to") == "stuck" and detail.get("note") not in parked):
            found.append((merge, r["uid"], r["object_id"], run_time.seconds(r["created_at"]), detail))
    return found


def _questions(c: sqlite3.Connection, pid: str) -> list[sqlite3.Row]:
    """The questions of agents that a person decided, or that wait for one."""
    return c.execute("SELECT id, task_id, agent_id, title, created_at, decided_at, gate = 'stuck' OR"
                     " COALESCE(json_extract(payload, '$.blocking'), 0) AS blocks FROM approval WHERE project_id = ?"
                     f" AND (gate = 'question' OR gate = 'stuck' AND NOT ({compare.STUCK}))"
                     " AND (mode = 'human' OR decider_kind = 'human') ORDER BY created_at, id", (pid,)).fetchall()


def _waited(rows: list[sqlite3.Row], until: int) -> int:
    """Seconds in which at least one of these questions held up its asker, up to `until`."""
    total, reached = 0, 0
    for q in rows:  # oldest first
        if not q["blocks"]:
            continue
        end = min(run_time.seconds(q["decided_at"]) if q["decided_at"] else until, until)
        total += max(0, end - max(run_time.seconds(q["created_at"]), reached))
        reached = max(reached, end)
    return total


def _period(c: sqlite3.Connection, pid: str, pieces: list[time_api.Piece], since: int, until: int) -> dict:
    tasks = _tasks(c, pid)
    finished = time_api._done_tasks(c, pid)
    done = [t for t in tasks if t in finished and since <= finished[t] < until]
    seconds: dict[str, int] = {}
    for p in pieces:
        if p.task in tasks and p.agent == tasks[p.task]["agent_id"] and p.kind in time_api.WORK_KINDS:
            seconds[p.task] = seconds.get(p.task, 0) + p.ended - p.started
    results = [r for r in c.execute("SELECT task_id, outcome, ran_at FROM test_result WHERE project_id = ?"
                                    " AND outcome != 'skipped'", (pid,)) if _within(r["ran_at"], since, until)]
    stuck = [r["agent_id"] for r in c.execute(
        f"SELECT agent_id, created_at FROM approval WHERE project_id = ? AND {compare.STUCK}", (pid,))
        if _within(r["created_at"], since, until)]
    moves = [(merge, tasks[t]["agent_id"]) for merge, _, t, ts, _ in _moves(c, pid, tasks, since) if since <= ts < until]
    asked = [q for q in _questions(c, pid) if since <= run_time.seconds(q["created_at"]) < until]
    agents = {}
    roles: dict[str, list[str]] = {}
    for a in c.execute("SELECT id, role_id FROM agent WHERE project_id = ? AND role_id != ? ORDER BY id",
                       (pid, appraisal_writer.ROLE)).fetchall():  # the writer is never reviewed
        aid = a["id"]
        mine = {t for t, row in tasks.items() if row["agent_id"] == aid}
        ran = {p.run for p in pieces if p.agent == aid and p.ended > since and p.started < until}
        tested = [r["outcome"] for r in results if r["task_id"] in mine]
        figures = {
            "role_id": a["role_id"], **_per_task(c, pid, [t for t in done if t in mine], seconds, 0, until),
            **time_api._reviews(c, pid, mine, since, until),
            "test_runs": len(tested),
            "test_fail_rate": sum(o != "pass" for o in tested) / len(tested) if tested else None,
            "stuck": stuck.count(aid), "merge_fails": moves.count((True, aid)), "stopped": moves.count((False, aid)),
            **time_api._tokens(c, pid, ran)}
        if figures["tasks_done"] or figures["reviewed_tasks"] or tested or figures["stuck"] or figures["merge_fails"] or figures["stopped"] or ran:
            agents[aid] = figures
            roles.setdefault(a["role_id"], []).append(aid)
    sized: dict[str, dict] = {}
    for role, members in roles.items():
        sized[role] = {}
        for size in SIZES:
            sides = {a: [t for t in done if tasks[t]["agent_id"] == a and _size(tasks[t]["owns"]) == size]
                     for a in members}
            enough = {a: _per_task(c, pid, tids, seconds, 0, until)
                      for a, tids in sides.items() if len(tids) >= MIN_PER_SIDE}
            sized[role][size] = enough if len(enough) > 1 else None
    return {"agents": agents, "roles": sized, "questions": {"to_person": len(asked), "waited_seconds": _waited(asked, until)}}


def numbers(c: sqlite3.Connection, pid: str, since: int | None, until: int) -> dict:
    """{"now": {agents, roles}, "before": the same for the period of the same length before, or None}."""
    runs = c.execute("SELECT r.id, r.agent_id, r.task_id, r.mode, r.started_at, a.role_id FROM run r LEFT JOIN agent a"
                     " ON a.project_id = r.project_id AND a.id = r.agent_id WHERE r.project_id = ?"
                     " ORDER BY r.started_at, r.rowid", (pid,)).fetchall()
    pieces = time_api._pieces(c, pid, runs)
    return {"now": _period(c, pid, pieces, since or 0, until),
            "before": None if since is None else _period(c, pid, pieces, 2 * since - until, since)}


def suggestions(c: sqlite3.Connection, pid: str) -> list[dict]:
    """One entry per agent of the crew with SUGGEST_AFTER or more tasks done since their last review or a finished review
    of the whole crew, or since every done task when they never had one: {"agent", "count", "since_last"}, in agent id order.
    Retired agents and the writer are never named. The Reviews view turns these into a line; nothing starts by itself."""
    tasks = _tasks(c, pid)
    finished = time_api._done_tasks(c, pid)
    out: list[dict] = []
    for a in c.execute("SELECT id FROM agent WHERE project_id = ? AND role_id != ? AND def_status != 'retired'"
                       " ORDER BY id", (pid, appraisal_writer.ROLE)):
        aid = a["id"]
        last = c.execute("SELECT until FROM appraisal WHERE project_id = ? AND subject IN (?, 'crew')"
                         " AND state = 'done' ORDER BY rowid DESC LIMIT 1", (pid, aid)).fetchone()
        since = last["until"] if last else None
        count = sum(1 for tid, ts in finished.items()
                    if tid in tasks and tasks[tid]["agent_id"] == aid and (since is None or ts >= since))
        if count >= SUGGEST_AFTER:
            out.append({"agent": aid, "count": count, "since_last": since is not None})
    return out


def _findings(stored: str) -> list[dict]:
    try:
        found = json.loads(stored)
    except (ValueError, RecursionError):
        return []
    return [f for f in found if isinstance(f, dict)] if isinstance(found, list) else []


def _stops(c: sqlite3.Connection, pid: str, tasks: dict[str, sqlite3.Row], root: str, since: int,
           until: int) -> list[dict]:
    """What held the project up in the period: a task that became stuck, a failed merge check, a question to a person.
    `stop` marks them: they may be the process's or the lead's doing, not the builder's."""
    out: list[dict] = []

    def add(eid: str, agent: str | None, tid: str | None, ts: int, text: str, link: str) -> None:
        if since <= ts < until:
            out.append({"id": eid, "good": False, "stop": True, "agent_id": agent, "task_id": tid, "at": ts,
                        "text": text, "link": link})

    for merge, uid, tid, ts, detail in _moves(c, pid, tasks, since):
        text = (f"merge check failed: {detail.get('reason')}" if merge
                else f"the task became stuck: {detail.get('note') or 'no reason recorded'}")
        add(f"{'merge' if merge else 'blocked'}:{uid}", tasks[tid]["agent_id"], tid, ts, text,
            f"{root}/outcomes?task={quote(tid, safe='')}")
    for r in _questions(c, pid):
        waited = (", still waiting" if not r["decided_at"] else f", the project waited {_waited([r], until) // 60} min"
                  ) if r["blocks"] else ""
        builder = tasks[r["task_id"]]["agent_id"] if r["task_id"] in tasks else None
        add(f"question:{r['id']}", r["agent_id"] or builder, r["task_id"], run_time.seconds(r["created_at"]),
            f"question to a person{waited}: {r['title']}", f"{root}/approvals")
    return out


def evidence(c: sqlite3.Connection, pid: str, since: int | None, until: int) -> list[dict]:
    """The mistakes and the good work of the period, oldest first. Each entry: id (stable), good, agent_id, role_id,
    task_id, at (seconds), text and link (a path of the UI). Only work of an agent of the crew, not of the writer."""
    since = since or 0
    tasks = _tasks(c, pid)
    roles = dict(c.execute("SELECT id, role_id FROM agent WHERE project_id = ?", (pid,)).fetchall())
    root = f"/p/{quote(pid)}"
    out: list[dict] = []

    def add(eid: str, good: bool, tid: str, ts: int, text: str, link: str | None = None) -> None:
        if since <= ts < until:
            out.append({"id": eid, "good": good, "agent_id": tasks[tid]["agent_id"], "task_id": tid, "at": ts,
                        "text": text, "link": link or f"{root}/outcomes?task={quote(tid, safe='')}"})

    first: set[str] = set()
    for r in c.execute("SELECT uid, task_id, run_id, verdict, summary, findings, created_at FROM review"
                       " WHERE project_id = ? ORDER BY created_at, rowid", (pid,)).fetchall():
        tid, ts = r["task_id"], run_time.seconds(r["created_at"])
        if tid not in tasks:
            continue
        if tid not in first and r["verdict"] == "approve":
            add(f"first_pass:{tid}", True, tid, ts, f"approved at the first review: {tasks[tid]['title']}")
        first.add(tid)
        if r["verdict"] != "changes":
            continue
        link = f"{root}/runs/{quote(r['run_id'])}" if r["run_id"] else None
        blocking = [(n, f) for n, f in enumerate(_findings(r["findings"])) if f.get("severity") not in ("nit", "advisory")]
        for n, f in blocking:
            where = ":".join(str(f[k]) for k in ("file", "line") if f.get(k))
            add(f"finding:{r['uid']}:{n}", False, tid, ts, ": ".join(x for x in (where, f.get("text")) if x), link)
        if not blocking:
            add(f"finding:{r['uid']}:0", False, tid, ts, r["summary"], link)

    results: dict[str, list[sqlite3.Row]] = {}
    for r in c.execute("SELECT uid, task_id, kind, command, outcome, ran_at FROM test_result WHERE project_id = ?"
                       " AND outcome != 'skipped' ORDER BY ran_at, rowid", (pid,)).fetchall():
        if r["task_id"] in tasks:
            results.setdefault(r["task_id"], []).append(r)
            if r["outcome"] != "pass":
                add(f"test:{r['uid']}", False, r["task_id"], run_time.seconds(r["ran_at"]),
                    f"{r['kind']} {r['outcome']}: {r['command']}")

    for r in c.execute(f"SELECT id, task_id, agent_id, title, created_at FROM approval WHERE project_id = ?"
                       f" AND {compare.STUCK} ORDER BY created_at, id", (pid,)).fetchall():
        ts = run_time.seconds(r["created_at"])
        if since <= ts < until:
            out.append({"id": f"stuck:{r['id']}", "good": False, "agent_id": r["agent_id"], "task_id": r["task_id"],
                        "at": ts, "text": r["title"], "link": f"{root}/approvals"})

    out += _stops(c, pid, tasks, root, since, until)
    refused = {t for merge, _, t, _, _ in _moves(c, pid, tasks, since) if merge}  # never "every check green" of these
    finished = time_api._done_tasks(c, pid)
    for tid, rows in results.items():
        if tid in finished and tid not in refused and all(r["outcome"] == "pass" for r in rows):
            add(f"green:{tid}", True, tid, finished[tid], f"done with every check green: {tasks[tid]['title']}")
    out = [{**e, "role_id": roles.get(e["agent_id"])} for e in out]
    # no role: nobody's, or of an agent that left the crew, for whom nothing can be proposed
    return sorted((e for e in out if e["role_id"] not in (None, appraisal_writer.ROLE)), key=lambda e: e["at"])
