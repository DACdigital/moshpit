"""A wanted change of behaviour makes a scenario of an earlier item wrong. Here it is ordered and decided: by a person,
or in an autonomous project by the lead when a person's own words ask for it. Nothing on main changes here."""

import json
import re
import sqlite3
from typing import NoReturn

from moshpit import audit, db
from moshpit.flow import acceptance, forge_flow, po
from moshpit.gates import tasks
from moshpit.gates.errors import GateError

PENDING = "SCENARIO_CHANGE_PENDING"  # a code task waits for the new tests of its change
OPEN = "status IN ('proposed','approved')"
SIGNED = "signed documents"  # the audit row with the brief as it was signed
GATE = "scenario_change"
MAX_REASON = 2000
FIELDS = ("given", "when", "then")


def _words(text: str) -> str:
    return " ".join(str(text).split())


def _signed_brief(conn: sqlite3.Connection, pid: str) -> tuple[list[str], str | None]:
    row = conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND action = ? ORDER BY id DESC LIMIT 1",
                       (pid, SIGNED)).fetchone()
    if not row:
        return [], "there is no record of the brief as it was signed"
    d = json.loads(row["detail"])
    if d["kind"] != "human":
        return [], "the brief was not signed by a person"
    return list(d["brief"].values()), None


def _answer(conn: sqlite3.Connection, pid: str, aid: str) -> tuple[list[str], str | None]:
    """The words of a person in answer to a question: the latest override, else the answer a person gave."""
    a = conn.execute("SELECT gate, status, decider_kind, answer FROM approval WHERE project_id = ? AND id = ?",
                     (pid, aid)).fetchone()
    if not a or a["gate"] not in ("question", "stuck"):
        return [], f"{aid} is not a question"
    new = conn.execute(
        "SELECT o.detail FROM audit_event r JOIN audit_event o ON o.project_id = r.project_id AND o.object_id ="
        " r.object_id AND o.action = 'overrode decision' WHERE r.project_id = ? AND r.action = 'recorded decision'"
        " AND json_extract(r.detail, '$.approval') = ? ORDER BY o.id DESC LIMIT 1", (pid, aid)).fetchone()
    if new:
        said = json.loads(new["detail"]).get("answer")
        return ([said], None) if said else ([], f"the answer of {aid} was replaced, and the new words are not kept")
    if a["status"] != "answered" or a["decider_kind"] != "human":
        return [], f"a person did not answer {aid}"
    given = json.loads(a["answer"])
    return [po.answer_text(x) for x in (given.values() if isinstance(given, dict) else [given])], None


def all_failed_runs(conn: sqlite3.Connection, pid: str, tid: str) -> int:
    return conn.execute("SELECT COUNT(*) AS n FROM test_result WHERE project_id = ? AND task_id = ? AND kind = 'tests'"
                        " AND outcome != 'pass'", (pid, tid)).fetchone()["n"]


def check_source(conn: sqlite3.Connection, pid: str, source: str | None, quote: str) -> str | None:
    """Why `source` ("brief" or the id of an answered question) is not a person's word for `quote`, or None."""
    if not source:
        return "no source is given"
    texts, why = _signed_brief(conn, pid) if source == "brief" else _answer(conn, pid, source)
    if why:
        return why
    if not _words(quote) or not any(_words(quote) in _words(t) for t in texts):
        return f"the quoted words are not in {source}"
    return None


def clean_changes(raw: object, old: dict[str, dict]) -> list[dict]:
    """[{id, old: {title, given, when, then}, new: {given, when, then} or None when the scenario is removed}]."""
    def bad(why: str) -> NoReturn:
        raise GateError(422, "BAD_CHANGE", why)

    if not isinstance(raw, list) or not raw:
        bad("name the scenarios to change: a list of {id, given, when, then} or {id, removed: true}")
    out: dict[str, dict] = {}
    for s in raw:
        sid = str(s.get("id", "")) if isinstance(s, dict) else ""
        if sid not in old or sid in out:
            bad(f"'{sid[:40]}' is not a scenario of the item, or is named twice")
        new = None
        if s.get("removed"):
            if any(k in s for k in FIELDS):
                bad(f"scenario {sid}: removed, or new text, not both")
        else:
            new = {k: str(s.get(k) or "").strip() for k in FIELDS}
            if not all(new.values()) or max(map(len, new.values())) > acceptance.MAX_TEXT:
                bad(f"scenario {sid} needs given, when and then, each at most {acceptance.MAX_TEXT} characters")
        out[sid] = {"id": sid, "old": {k: old[sid].get(k, "") for k in ("title", *FIELDS)}, "new": new}
    return list(out.values())


def decider(*, by_person: bool, autonomous: bool, source_problem: str | None, removes_last: bool) -> str | None:
    """Who has decided the change the moment it is ordered: "person", "lead", or None when a person is still to."""
    if by_person:
        return "person"
    return "lead" if autonomous and not source_problem and not removes_last else None


def order(conn: sqlite3.Connection, project: dict, tid: str, item: str, scenarios: object, reason: str, source: str | None,
          quote: str | None, *, actor_type: str, actor_id: str) -> dict:
    """Check and record an order. The caller holds the write lock, and asks a person when the status is "proposed"."""
    pid = project["id"]
    reason, quote = (reason or "").strip(), (quote or "").strip()
    if not reason:
        raise GateError(422, "REASON_REQUIRED", "say why the scenario is to change")
    t = tasks.get(conn, pid, tid)
    if t["status"] in ("done", "cancelled"):
        raise GateError(409, "TASK_CLOSED", f"{tid} is {t['status']}: name the task that changes the behaviour")
    if not acceptance.is_builder(t):
        raise GateError(409, "NOT_A_CODE_TASK", f"{tid} does not build code")
    if t["merges_on_github"] or t["pr_number"] or forge_flow.gets_pr(conn, project) is not False:
        raise GateError(409, "NOT_AVAILABLE", "a scenario cannot be changed yet in a project that merges on GitHub")
    s = acceptance.get_set(conn, pid, item)
    if item == t["item_id"] or not s or s["status"] != "approved" or not s["scenarios"]:
        raise GateError(409, "NOT_AN_EARLIER_ITEM", f"{item[:40]} is not an earlier item with approved scenarios")
    changes = clean_changes(scenarios, {x["id"]: x for x in s["scenarios"]})
    if conn.execute(f"SELECT 1 FROM scenario_change WHERE project_id = ? AND code_task = ? AND item_id = ? AND {OPEN}",
                    (pid, tid, item)).fetchone():
        raise GateError(409, "CHANGE_OPEN", f"{tid} has an open change for {item} already")
    problem = check_source(conn, pid, source, quote)
    removes_last = {x["id"] for x in s["scenarios"]} <= {c["id"] for c in changes if c["new"] is None}
    who = decider(by_person=actor_type == "human", autonomous=project["autonomy"] == "autonomous",
                  source_problem=problem, removes_last=removes_last)
    row = {"id": f"SC-{db.next_id(conn, pid, 'scenario_change')}", "code_task": tid, "item_id": item,
           "changes": changes, "reason": reason[:MAX_REASON], "source": source, "quote": quote,
           "source_problem": problem, "decider": who, "status": "approved" if who else "proposed",
           "approval_id": None}
    conn.execute(
        "INSERT INTO scenario_change (project_id, id, code_task, item_id, scenarios, reason, source, quote, decider,"
        " status, failed_before, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (pid, row["id"], tid, item, db.dumps(changes), row["reason"], source, quote, who, row["status"],
         all_failed_runs(conn, pid, tid), db.now()))
    audit.record(conn, pid, "ordered scenario change", "task", tid,
                 {k: row[k] for k in ("id", "item_id", "changes", "reason", "source", "quote", "source_problem",
                                      "decider")}, actor_type=actor_type, actor_id=actor_id)
    return row


def asked(conn: sqlite3.Connection, pid: str, change_id: str, approval_id: str) -> None:
    conn.execute("UPDATE scenario_change SET approval_id = ? WHERE project_id = ? AND id = ?",
                 (approval_id, pid, change_id))


def decided(conn: sqlite3.Connection, a: dict) -> dict:
    """The person's yes or no on the gate of a change (a withdrawn gate is a no)."""
    status = "approved" if a["status"] == "approved" else "rejected"
    conn.execute("UPDATE scenario_change SET status = ?, decider = 'person' WHERE project_id = ? AND id = ? AND"
                 " status = 'proposed'", (status, a["project_id"], a["payload"]["change_id"]))
    conn.commit()
    return {"scenario_change": status}


def new_tests(conn: sqlite3.Connection, project: dict, tid: str) -> list[tuple[str, str]]:
    """[(item, commit)]: the reviewed new tests of the open changes of this code task. Raises PENDING while one of them
    has none yet: the old tests must not judge the new behaviour."""
    out = []
    for r in conn.execute(f"SELECT id, item_id, status, test_task FROM scenario_change WHERE project_id = ? AND"
                          f" code_task = ? AND {OPEN} ORDER BY rowid", (project["id"], tid)).fetchall():
        commit = r["status"] == "approved" and r["test_task"] and acceptance.reviewed_commit(conn, project, r["test_task"])
        if not commit:
            raise GateError(409, PENDING, f"task {tid} waits for the new tests of {r['item_id']} ({r['id']})")
        out.append((r["item_id"], commit))
    return out


def writes_new_tests(conn: sqlite3.Connection, pid: str, tid: str) -> bool:
    """The task writes the new tests of an open change: they need the code, so the project tests are not run on it."""
    return conn.execute(f"SELECT 1 FROM scenario_change WHERE project_id = ? AND test_task = ? AND {OPEN}",
                        (pid, tid)).fetchone() is not None


def hint(conn: sqlite3.Connection, pid: str, task: dict, log: str) -> str:
    """What to say when the project tests fail in the tests of an earlier item ("" otherwise)."""
    for item in dict.fromkeys(re.findall(r"tests/acceptance/([A-Za-z0-9-]+)/", log)):
        s = acceptance.get_set(conn, pid, item)
        if item != task.get("item_id") and s and s["status"] == "approved":
            return (f"A test in tests/acceptance/{item}/ fails. It belongs to an earlier item: do not change it. If the "
                    "change of behaviour is wanted, the lead orders it with moshpit_scenario_change (task "
                    f"{task['id']}, item {item}).")
    return ""
