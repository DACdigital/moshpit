"""A wanted change of behaviour makes a scenario of an earlier item wrong, or a test file of the project that has no
spec. Here the change is ordered and decided: by a person, or in an autonomous project by the lead when a person's own
words ask for it. Nothing on main changes here. A row of project files has no item: its `scenarios` are the files."""

import ast
import json
import re
import sqlite3
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import NoReturn

from moshpit import audit, db, gitsafe, notes
from moshpit.flow import acceptance, forge_flow, po
from moshpit.gates import approvals, tasks
from moshpit.gates.errors import GateError

PENDING = "SCENARIO_CHANGE_PENDING"  # a code task waits for the new tests of its change
OPEN = "status IN ('proposed','approved')"
SIGNED = "signed documents"  # the audit row with the brief as it was signed
GATE = "scenario_change"
MAX_REASON = 2000
MAX_SOURCE, MAX_QUOTE = 40, 2000
QUOTE_WORDS = 4  # a shorter quote must be the whole text
PUNCTUATION = ".,;:!?\"'()[]{}<>*`"
FIELDS = ("given", "when", "then")
MAX_FILES, MAX_PATH = 20, 200
SAFE_PATH = re.compile(r"[A-Za-z0-9_@+-][A-Za-z0-9_@+.-]*(/[A-Za-z0-9_@+-][A-Za-z0-9_@+.-]*)*")  # no dot folder, no glob
TEST_PATH = re.compile(r"(.*/)?((tests?|__tests__)/.+|test_[^/]*\.py|[^/]*_test\.(py|go)|[^/]*\.(test|spec)\.[cm]?[jt]sx?)")


def _words(text: str) -> list[str]:
    """The words of a text, without the punctuation around them ("-1" keeps its sign)."""
    return [w for w in (x.strip(PUNCTUATION) for x in str(text).split()) if w]


def _quotes(quote: str, text: str) -> bool:
    """The quote is the whole text, or at least QUOTE_WORDS whole words of it in a row. moshpit cannot see that a quote
    leaves out a "not": who reads an order gets the whole text too."""
    q, t = _words(quote), _words(text)
    if not q or len(q) < QUOTE_WORDS and q != t:
        return False
    return any(t[i:i + len(q)] == q for i in range(len(t) - len(q) + 1))


# (why it is no source, [(question or section, a person's words, the same with their notes)])
Source = tuple[str | None, list[tuple[str, str, str]]]


def _signed_brief(conn: sqlite3.Connection, pid: str) -> Source:
    row = conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND action = ? ORDER BY id DESC LIMIT 1",
                       (pid, SIGNED)).fetchone()
    if not row:
        return "there is no record of the brief as it was signed", []
    d = json.loads(row["detail"])
    if d["kind"] != "human":
        return "the brief was not signed by a person", []
    return None, [(name, text, text) for name, text in d["brief"].items()]


def _answer(conn: sqlite3.Connection, pid: str, aid: str) -> Source:
    """What a person said in answer to each question of an approval: the last of the overrides, else the answer a person
    gave. With their notes, which are no source but may hold a condition."""
    a = conn.execute("SELECT gate, status, decider_kind, answer, title, payload, decision_note FROM approval WHERE"
                     " project_id = ? AND id = ?", (pid, aid)).fetchone()
    if not a or a["gate"] not in ("question", "stuck"):
        return f"{aid} is not a question", []
    pairs = po.answer_pairs({"payload": json.loads(a["payload"] or "{}"), "title": a["title"], "answer": json.loads(a["answer"])}) \
        if a["status"] == "answered" else []
    noted = a["decision_note"] or ""
    said = {q: (text, [("note", noted)]) for q, text in pairs} if a["decider_kind"] == "human" else {}
    for row in conn.execute("SELECT object_id, detail FROM audit_event WHERE project_id = ? AND action = 'recorded"
                            " decision' AND json_extract(detail, '$.approval') = ? ORDER BY id", (pid, aid)).fetchall():
        did, last = row["object_id"], None
        while o := conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND action = 'overrode decision'"
                                " AND object_id = ?", (pid, did)).fetchone():
            last = json.loads(o["detail"])  # an override replaces a decision, and can itself be overridden
            did = last["new"]
        if not last:
            continue
        if not last.get("answer"):
            return f"the answer of {aid} was replaced, and the new words are not kept", []
        question = json.loads(row["detail"]).get("question") or (pairs[0][0] if len(pairs) == 1 else None)
        if question is None:
            return f"an answer of {aid} was replaced, and which question it answered is not kept", []
        said[question] = (last["answer"], [("note", last.get("note") or ""), ("note on the replaced answer", noted)])
    if not said:
        return f"a person did not answer {aid}", []
    return None, [(q, text, text + "".join(f"\n({label}: {note})" for label, note in notes if note))
                  for q, (text, notes) in said.items()]


def all_failed_runs(conn: sqlite3.Connection, pid: str, tid: str) -> int:
    return conn.execute("SELECT COUNT(*) AS n FROM test_result WHERE project_id = ? AND task_id = ? AND kind = 'tests'"
                        " AND outcome != 'pass'", (pid, tid)).fetchone()["n"]


def _spec(conn: sqlite3.Connection, pid: str, item: str) -> Source:
    """The spec of the item, only as a person approved it: the one place that says who may have approved it."""
    row = conn.execute("SELECT body FROM spec WHERE project_id = ? AND item_id = ? AND status = 'approved'",
                       (pid, item)).fetchone()
    if not row:
        return f"{item} has no approved spec", []
    by = conn.execute("SELECT json_extract(detail, '$.approval') AS aid FROM audit_event WHERE project_id = ? AND"
                      " action = 'approved spec' AND object_id = ? AND json_extract(detail, '$.by') = 'human' AND"
                      " json_extract(detail, '$.sha') = ? ORDER BY id DESC LIMIT 1",
                      (pid, item, approvals.spec_sha(row["body"]))).fetchone()
    if not by:
        return (f"there is no record that a person approved the spec of {item} as it is now (an older approval was not "
                "recorded): name the person's words it goes back to"), []
    return None, [(f"spec of {item}, approved by a person in {by['aid']}", part, part)
                  for part in re.split(r"\n\s*\n", row["body"])]


def _decision(conn: sqlite3.Connection, pid: str, did: str) -> Source:
    """A recorded decision a person made: the answers of its question, else the note they decided it with."""
    row = conn.execute("SELECT json_extract(detail, '$.approval') AS aid FROM audit_event WHERE project_id = ? AND"
                       " action = 'recorded decision' AND object_id = ? ORDER BY id DESC LIMIT 1", (pid, did)).fetchone()
    a = row and conn.execute("SELECT gate, decider_kind, decision_note FROM approval WHERE project_id = ? AND id = ?",
                             (pid, row["aid"])).fetchone()
    if not a:
        return f"{did} is not a recorded decision", []
    if a["gate"] in ("question", "stuck"):
        return _answer(conn, pid, row["aid"])
    if conn.execute("SELECT 1 FROM audit_event WHERE project_id = ? AND action = 'overrode decision' AND object_id = ?",
                    (pid, did)).fetchone():
        return f"{did} was replaced", []
    if a["decider_kind"] != "human" or not a["decision_note"]:
        return f"{did} holds no words of a person", []
    return None, [(did, a["decision_note"], a["decision_note"])]


def _project_source(conn: sqlite3.Connection, pid: str, source: str, item: str) -> Source | None:
    """The sources that only a change of project files has: the spec of the task's item, a recorded decision, and what
    the person typed for a planning. None for another one."""
    if source == "spec":
        return _spec(conn, pid, item)
    if source.startswith("D-"):
        return _decision(conn, pid, source)
    if notes.is_request(conn, pid, source):
        text = conn.execute("SELECT text FROM feedback_note WHERE id = ?", (source,)).fetchone()["text"]
        return None, [("what the person asked for", text, text)]
    return None


def check_source(conn: sqlite3.Connection, pid: str, source: str | None, quote: str,
                 files_of: str | None = None) -> tuple[str | None, str | None, str | None]:
    """(why `source` is not a person's word for `quote` or None, the question or section, the whole text).
    `source` is "brief" or the id of an answered question. `files_of`: the item of a change of project files, which has
    more sources (`_project_source`)."""
    if not source:
        return "no source is given", None, None
    own = _project_source(conn, pid, source, files_of) if files_of else None
    why, texts = own or (_signed_brief(conn, pid) if source == "brief" else _answer(conn, pid, source))
    if why:
        return why, None, None
    for about, words, said in texts:
        if _quotes(quote, words):
            return None, about, said
    if own or source == "brief":
        return f"the quoted words are not in {source}", None, None
    answers = "; ".join(said for _, _, said in texts)  # who is asked to decide reads what did not hold the quote
    return f"the quoted words are not in {source}", texts[0][0], answers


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


def _is_file(repo: Path | str, commit: str, path: str) -> bool:
    """`path` is a plain file at `commit`: no folder, no link."""
    meta, _, name = _git(repo, "ls-tree", commit, "--", path).partition("\t")
    return name == path and meta.split()[0] in ("100644", "100755")


def _specified(conn: sqlite3.Connection, pid: str, path: str) -> bool:
    """`path` is an acceptance test moshpit has a spec or scenarios for: its folder is an item's. It changes by an order
    for that item's scenarios, never by name."""
    if not path.startswith("tests/acceptance/") or path.count("/") < 3:
        return False
    item = path.split("/")[2]
    return conn.execute("SELECT 1 FROM spec WHERE project_id = ? AND item_id = ? UNION SELECT 1 FROM scenario_set WHERE"
                        " project_id = ? AND item_id = ?", (pid, item, pid, item)).fetchone() is not None


def clean_files(conn: sqlite3.Connection, pid: str, repo: str, main: str, raw: object) -> list[str]:
    """The test files of the project an order may name: on main, plain, none that moshpit keeps for itself or that
    steers a test run. An acceptance test with no spec is one of them."""
    if not isinstance(raw, list) or not 0 < len(raw) <= MAX_FILES:
        raise GateError(422, "BAD_CHANGE", f"name the test files to change: a list of at most {MAX_FILES} paths")
    for path in map(str, raw):
        name = path.rsplit("/", 1)[-1]
        if (len(path) > MAX_PATH or not SAFE_PATH.fullmatch(path) or not TEST_PATH.fullmatch(path)
                or _specified(conn, pid, path) or acceptance.STEERS_RE.fullmatch(path)
                or name in ("conftest.py", "__init__.py") or not _is_file(repo, main, path)):
            raise GateError(422, "NOT_A_TEST_FILE", f"'{path[:MAX_PATH]}' is not a test file of the project on main that "
                            "an order may name (a plain file under tests/ or named like a test; not an acceptance test "
                            "of an item with a spec, not a file that steers the test run)")
    return list(dict.fromkeys(map(str, raw)))


def paths(item: str, changes: list[dict]) -> list[str]:
    """What the merge of the code takes from the test task's commit: the item's test folder, or the named files."""
    return [f"tests/acceptance/{item}"] if item else [c["file"] for c in changes]


def pinned_paths(pin: dict) -> list[str]:
    return pin.get("named") or [f"tests/acceptance/{pin['item']}"]


def kept_out(conn: sqlite3.Connection, pid: str, tid: str) -> set[str]:
    """The project files named in any change the task wrote: its own merge never changes them, in any state of the
    change. Only the merge of the code brings them."""
    rows = conn.execute("SELECT scenarios FROM scenario_change WHERE project_id = ? AND test_task = ? AND item_id = ''",
                        (pid, tid)).fetchall()
    return {c["file"] for r in rows for c in json.loads(r["scenarios"])}


def unnamed_tests(conn: sqlite3.Connection, pid: str, task: dict, changed: set[str]) -> set[str]:
    """Of `changed`, the test files that a task which writes a change of project files must not take to main itself:
    every one outside its own item's folder. A named one goes with the code (`kept_out`)."""
    if not kept_out(conn, pid, task["id"]):
        return set()
    own = f"tests/acceptance/{task['item_id']}/"
    return {p for p in changed if not p.startswith(own)
            and (re.fullmatch(TEST_PATH.pattern, p, re.S) or p.rsplit("/", 1)[-1] == "conftest.py")}


def code_tasks_of(conn: sqlite3.Connection, pid: str, test_task: str) -> list[str]:
    """The code tasks whose approved changes this test task writes."""
    return [r["code_task"] for r in conn.execute("SELECT DISTINCT code_task FROM scenario_change WHERE project_id = ? AND"
                                                 " test_task = ? AND status = 'approved'", (pid, test_task)).fetchall()]


def open_test_task(conn: sqlite3.Connection, pid: str, task: dict) -> str | None:
    """The test task of the task's own item while it can still write tests, else None."""
    s = acceptance.get_set(conn, pid, task["item_id"]) if task["item_id"] else None
    row = conn.execute("SELECT id FROM task WHERE project_id = ? AND id = ? AND status NOT IN ('done','cancelled')",
                       (pid, s and s["test_task_id"])).fetchone()
    return row["id"] if row else None


def hand_to_tests(conn: sqlite3.Connection, pid: str, change_id: str) -> None:
    """Write an approved change into the task of its test task, which its writer and its reviewer read."""
    r = conn.execute("SELECT * FROM scenario_change WHERE project_id = ? AND id = ?", (pid, change_id)).fetchone()
    changes = json.loads(r["scenarios"])
    folder = f"tests/acceptance/{r['item_id']}"
    if r["item_id"]:
        head = (f"Wanted change {change_id} of the scenarios of {r['item_id']} (it wins over the scenario file and the"
                f" spec). Change only the tests of these scenarios, in {folder}/; leave every other test there as it is.")
    else:
        head = (f"Wanted change {change_id} of test files of the project: {', '.join(paths('', changes))}. Change only "
                "these files, and in them only the lines the new behaviour needs; remove, skip or loosen no other test. "
                f"They go to main with the code of {r['code_task']}, never with your branch.")
    lines = [head, f"Why: {r['reason']}"]
    if r["quote"]:
        lines.append(f'The words that ask for it: "{r["quote"]}"')
    if r["said"]:
        lines.append(f"The whole text they are from{f' ({r['question']})' if r['question'] else ''}: {r['said']}")
    for s in changes if r["item_id"] else []:
        old, new = s["old"], s["new"]
        lines.append(f"- {s['id']} is removed: delete its tests." if new is None else
                     f"- {s['id']} was: given {old['given']}; when {old['when']}; then {old['then']}.\n"
                     f"  {s['id']} is now: given {new['given']}; when {new['when']}; then {new['then']}.")
    owns = json.loads(tasks.get(conn, pid, r["test_task"])["owns"] or "[]")
    conn.execute("UPDATE task SET description = COALESCE(description, '') || ?, owns = ? WHERE project_id = ? AND id = ?",
                 ("\n\n" + "\n".join(lines), json.dumps(list(dict.fromkeys([*owns, *paths(r["item_id"], changes)]))), pid,
                  r["test_task"]))
    conn.execute("UPDATE scenario_change SET handed = (SELECT COALESCE(MAX(id), 0) FROM audit_event) WHERE project_id = ?"
                 " AND id = ?", (pid, change_id))


def review_question(conn: sqlite3.Connection, pid: str, tid: str) -> str:
    """What the reviewer of a test task with a wanted change is asked in addition."""
    kinds = {bool(r["item_id"]) for r in conn.execute(
        f"SELECT item_id FROM scenario_change WHERE project_id = ? AND test_task = ? AND {OPEN}", (pid, tid))}
    out = ""
    if True in kinds:
        out += ("This task changes tests of an earlier item (see \"Wanted change\" in its scope). For each scenario named "
                "there: does the new test ask exactly what the quoted words ask, nothing weaker? If no, or you are not "
                "sure, that is blocking (verdict changes). So is a change to any other test of that folder.\n")
    if False in kinds:
        out += ("This task changes test files of the project (see \"Wanted change\" in its scope). Read their diff: is "
                "every changed line needed for the new behaviour the quoted words ask, and does each test ask that, "
                "nothing weaker? A test removed, skipped or loosened beyond that, or a doubt, is blocking (verdict "
                "changes). Where its scope quotes words as the source, check that they really ask for this change: words "
                "that do not are blocking too.\n")
    return out


def test_folders(conn: sqlite3.Connection, project: dict, tid: str, own: str | None) -> str | tuple[str, ...] | None:
    """`own` (see acceptance.own_tests), plus what the changes this test task wrote brought to main."""
    if own is None:
        return None
    pid = project["id"]
    out = [own] if own else []
    for r in conn.execute("SELECT item_id, scenarios FROM scenario_change WHERE project_id = ? AND test_task = ? AND status ="
                          " 'merged' ORDER BY rowid", (pid, tid)).fetchall():
        where = [f"tests/acceptance/{r['item_id']}/"] if r["item_id"] else paths("", json.loads(r["scenarios"]))
        for path in where:  # only as it went to main with the code: the test task cannot take a change there on its own
            if gitsafe.run(project["repo_path"], "diff", "--quiet", project["main_branch"],
                           tasks.get(conn, pid, tid)["branch"], "--", path).returncode == 0:
                out.append(path)
    return tuple(out)


def decider(*, by_person: bool, autonomous: bool, source_problem: str | None, removes_last: bool) -> str | None:
    """Who has decided the change the moment it is ordered: "person", "lead", or None when a person is still to."""
    if by_person:
        return "person"
    return "lead" if autonomous and not source_problem and not removes_last else None


def order(conn: sqlite3.Connection, project: dict, tid: str, item: str | None, scenarios: object, reason: str, source: str | None,
          quote: str | None, *, actor_type: str, actor_id: str, files: list | None = None) -> dict:
    """Check and record an order. The caller holds the write lock, and asks a person when the status is "proposed"."""
    pid = project["id"]
    reason, quote = (reason or "").strip(), (quote or "").strip()
    if not reason:
        raise GateError(422, "REASON_REQUIRED", "say why the scenario is to change")
    if len(source or "") > MAX_SOURCE or len(quote) > MAX_QUOTE:
        raise GateError(422, "BAD_SOURCE", f"the source is at most {MAX_SOURCE} characters, the quote {MAX_QUOTE}")
    t = tasks.get(conn, pid, tid)
    if t["status"] in ("done", "cancelled"):
        raise GateError(409, "TASK_CLOSED", f"{tid} is {t['status']}: name the task that changes the behaviour")
    if not acceptance.is_builder(t):
        raise GateError(409, "NOT_A_CODE_TASK", f"{tid} does not build code")
    if t["merges_on_github"] or t["pr_number"] or forge_flow.gets_pr(conn, project) is not False:
        raise GateError(409, "NOT_AVAILABLE", "a scenario cannot be changed yet in a project that merges on GitHub")
    main = gitsafe.branch_sha(project["repo_path"], project["main_branch"])
    if bool(item) == (files is not None and files != []) or not item and scenarios:
        raise GateError(422, "BAD_CHANGE", "name an earlier item and its scenarios, or test files of the project")
    item = item or ""
    if item:
        held = {x["item"]: x["scenarios"] for x in acceptance.earlier_items(conn, project, t, main)}  # as the merge check
        if item == t["item_id"] or item not in held:
            raise GateError(409, "NOT_AN_EARLIER_ITEM", f"{item[:40]} is not an earlier item whose tests are on main")
        changes = clean_changes(scenarios, {x["id"]: x for x in held[item]})
    else:
        changes = [{"file": f} for f in clean_files(conn, pid, project["repo_path"], main, files)]
    if not (test_task := open_test_task(conn, pid, t)):
        raise GateError(409, "NO_OPEN_TEST_TASK", f"no open test task can write the new tests for {tid}: the tests of "
                        "its own item are merged, or it has none."
                        + (f" To merge {tid} all the same, a person can waive the failing scenarios of {item}."
                           if item else " Next step: plan this change of behaviour as a new item with scenarios, and "
                           "order these files for its code task."))
    for open_ in conn.execute(f"SELECT code_task, item_id, scenarios FROM scenario_change WHERE project_id = ? AND {OPEN}",
                              (pid,)).fetchall():  # two tasks changing one path would wait for each other
        if set(paths(open_["item_id"], json.loads(open_["scenarios"]))) & set(paths(item, changes)):
            raise GateError(409, "CHANGE_OPEN", f"{open_['code_task']} has an open change for "
                            f"{item or 'one of these files'} already")
    problem, question, said = check_source(conn, pid, source, quote, None if item else t["item_id"])
    removes_last = bool(item) and {x["id"] for x in held[item]} <= {c["id"] for c in changes if c["new"] is None}
    who = decider(by_person=actor_type == "human", autonomous=project["autonomy"] == "autonomous",
                  source_problem=problem, removes_last=removes_last)
    row = {"id": f"SC-{db.next_id(conn, pid, 'scenario_change')}", "code_task": tid, "item_id": item,
           "changes": changes, "reason": reason[:MAX_REASON], "source": source, "quote": quote,
           "question": question, "said": said, "source_problem": problem, "decider": who, "status": "approved" if who else "proposed",
           "approval_id": None, "test_task": test_task}
    conn.execute(
        "INSERT INTO scenario_change (project_id, id, code_task, item_id, scenarios, reason, source, quote, decider,"
        " status, failed_before, question, said, created_at, test_task) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (pid, row["id"], tid, item, db.dumps(changes), row["reason"], source, quote, who, row["status"],
         all_failed_runs(conn, pid, tid), question, said, db.now(), test_task))
    audit.record(conn, pid, "ordered scenario change", "task", tid,
                 {k: row[k] for k in ("id", "item_id", "changes", "reason", "source", "quote", "question", "said",
                                      "source_problem", "decider")}, actor_type=actor_type, actor_id=actor_id)
    if who:
        hand_to_tests(conn, pid, str(row["id"]))
    return row


def asked(conn: sqlite3.Connection, pid: str, change_id: str, approval_id: str) -> None:
    conn.execute("UPDATE scenario_change SET approval_id = ? WHERE project_id = ? AND id = ?",
                 (approval_id, pid, change_id))


def decided(conn: sqlite3.Connection, a: dict) -> dict:
    """The person's yes or no on the gate of a change (a withdrawn gate is a no). For a task that is over by then, the
    change is withdrawn."""
    pid, tid = a["project_id"], a["payload"]["code_task"]
    over = tasks.get(conn, pid, tid)["status"]
    status = "approved" if a["status"] == "approved" else "rejected"
    why: dict[str, str] = {}
    change_id = a["payload"]["change_id"]
    test_task = open_test_task(conn, pid, tasks.get(conn, pid, tid))
    if status == "approved" and over in ("done", "cancelled"):
        status, why = "withdrawn", {"why": f"{tid} is {over}"}
    elif status == "approved" and not test_task:
        status, why = "withdrawn", {"why": "no test task is open any more"}
    changed = conn.execute("UPDATE scenario_change SET status = ?, decider = 'person' WHERE project_id = ? AND id = ?"
                           " AND status = 'proposed'", (status, pid, change_id)).rowcount
    if changed and status == "approved":
        hand_to_tests(conn, pid, change_id)
        why = {"test_task": str(test_task)}
    conn.commit()
    return {"scenario_change": status, **why}


def new_tests(conn: sqlite3.Connection, project: dict, tid: str) -> list[tuple[str, str]]:
    """[(path, commit)]: the reviewed new tests of the open changes of this code task. Raises PENDING while one of them
    has none yet: the old tests must not judge the new behaviour."""
    out: list[tuple[str, str]] = []
    for r in conn.execute(f"SELECT id, item_id, scenarios, status, test_task, handed FROM scenario_change WHERE project_id = ? AND"
                          f" code_task = ? AND {OPEN} ORDER BY rowid", (project["id"], tid)).fetchall():
        commit = r["status"] == "approved" and r["test_task"] and acceptance.reviewed_commit(conn, project, r["test_task"])
        if commit and not conn.execute("SELECT 1 FROM audit_event WHERE project_id = ? AND object_type = 'task' AND"
                                       " object_id = ? AND action = 'started review' AND id > ?",
                                       (project["id"], r["test_task"], r["handed"] or 0)).fetchone():
            commit = None  # reviewed before the reviewer was asked about the change
        if not commit:
            raise GateError(409, PENDING, f"task {tid} waits for the new tests of "
                            f"{r['item_id'] or 'the project'} ({r['id']})")
        out += [(path, commit) for path in paths(r["item_id"], json.loads(r["scenarios"]))]
    return out


def pins(conn: sqlite3.Connection, project: dict, tid: str) -> list[dict]:
    """[{id, item, commit, changes, reason, quote}]: what a merge of this task carries, pinned and shown by its gate.
    Raises PENDING as new_tests does."""
    commits = dict(new_tests(conn, project, tid))
    rows = conn.execute(f"SELECT id, item_id, scenarios, reason, quote, test_task FROM scenario_change WHERE project_id = ? AND"
                        f" code_task = ? AND {OPEN} ORDER BY rowid", (project["id"], tid)).fetchall()
    out = []
    for r in rows:
        item, changes = r["item_id"], json.loads(r["scenarios"])
        commit = commits[paths(item, changes)[0]]
        if not item:
            names = paths(item, changes)
            out.append({"id": r["id"], "item": "", "commit": commit, "changes": [], "named": names, "reason": r["reason"],
                        "quote": r["quote"], "writer": r["test_task"],
                        **beyond(project["repo_path"], project["main_branch"], names, commit, [], [])})
            continue
        s = acceptance.get_set(conn, project["id"], item)
        assert s  # an order is for an item with a scenario set
        ids = list(dict.fromkeys([x["id"] for x in s["scenarios"]] + [c["id"] for c in changes]))
        out.append({"id": r["id"], "item": item, "commit": commit, "changes": changes, "reason": r["reason"],
                    "quote": r["quote"], "writer": r["test_task"],
                    **beyond(project["repo_path"], project["main_branch"], item, commit, ids, [c["id"] for c in changes])})
    return out


def _applied(scenarios: list[dict], changes: list[dict]) -> list[dict]:
    """The scenarios of the item with the changes made."""
    new = {c["id"]: c["new"] for c in changes}
    return [s | (new.get(s["id"]) or {}) for s in scenarios if s["id"] not in new or new[s["id"]]]


def judged(specs: list[dict], pinned: list[dict]) -> None:
    """Tell the runs of the earlier items (flow/earlier.py) which of them have a wanted change, in place."""
    for spec in specs:
        for p in pinned:
            if p["item"] == spec["item"]:
                spec |= {"named": [c["id"] for c in p["changes"]], "new": p["commit"], "writer": p["writer"],
                         "new_scenarios": _applied(spec["scenarios"], p["changes"])}


def unpinned(conn: sqlite3.Connection, project: dict, tid: str, pinned: list[dict] | None) -> str | None:
    """Why the changes of the task are no longer the ones its merge gate was checked with, else None."""
    try:
        now = pins(conn, project, tid)
    except GateError:
        now = None
    return None if now == (pinned or []) else f"the wanted scenario change of {tid} changed since this merge was checked"


def _git(repo: Path | str, *args: str, env: dict | None = None, data: str | None = None) -> str:
    r = gitsafe.run(repo, *args, cwd=repo, input=data, env_extra=env)
    if r.returncode != 0:
        raise GateError(409, "GIT_FAILED", f"the new tests could not be put together: {r.stderr.strip()[:300]}")
    return r.stdout.strip()


def _tree_of(repo: str, commit: str, folder: str) -> str:
    return _git(repo, "ls-tree", commit, "--", folder).partition("\t")[0]


def require_current(repo: str, main: str, path: str, commit: str, test_task: str) -> None:
    """Refuse when main's tests at `path` are not the ones the test task started from: putting its version in place
    would undo what main got since."""
    there = _tree_of(repo, main, path)
    if there not in (_tree_of(repo, _git(repo, "merge-base", main, commit), path), _tree_of(repo, commit, path)):
        raise GateError(409, "TESTS_BEHIND", f"main has newer content in {path} than test task {test_task} started "
                        f"from: send {test_task} back to merge main into its branch")


def require_files(repo: str, pin: dict, test_task: str) -> None:
    """A named file that the test task removed would leave main with the code: refused."""
    for path in pin.get("named", []):
        if not _is_file(repo, pin["commit"], path):
            raise GateError(409, "TESTS_REMOVED", f"test task {test_task} removed {path}, or made it a link: send "
                            f"{test_task} back to change it instead")


def scenario_files(conn: sqlite3.Connection, project: dict, pinned: list[dict]) -> dict[str, str]:
    """The scenario files of the changed items as they are after the change, by path."""
    pid, out = project["id"], {}
    for p in pinned:
        if not p["item"]:
            continue
        s = acceptance.get_set(conn, pid, p["item"])
        assert s  # the pin was made from it
        title = conn.execute("SELECT title FROM roadmap_item WHERE project_id = ? AND id = ?", (pid, p["item"])).fetchone()
        out[f".moshpit/scenarios/{p['item']}.md"] = acceptance.render(
            p["item"], title["title"] if title else p["item"], _applied(s["scenarios"], p["changes"]), s["uncovered"],
            s["note"])
    return out


def build(repo: str, start: str, parents: list[str], folders: list[tuple[str, str]], files: dict[str, str],
          message: str) -> str:
    """A commit with the tree of `start`, where the test paths of `folders` ((path, commit): a folder or a file) and
    `files` are in place.
    The checkout and its index are not touched, and the same input gives the same commit."""
    with tempfile.TemporaryDirectory(prefix="moshpit-merge-") as tmp:
        when = _git(repo, "show", "-s", "--format=%cI", parents[0])
        env = {"GIT_INDEX_FILE": f"{tmp}/index", "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
        _git(repo, "read-tree", start, env=env)
        for path, commit in folders:
            _git(repo, "rm", "-r", "-q", "-f", "--cached", "--ignore-unmatch", "--", path, env=env)
            if entry := _tree_of(repo, commit, path):
                mode, kind, blob = entry.split()
                if kind == "blob":
                    _git(repo, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}", env=env)
                else:
                    _git(repo, "read-tree", f"--prefix={path}/", f"{commit}:{path}", env=env)
        for path, text in files.items():
            blob = _git(repo, "hash-object", "-w", "--stdin", data=text)
            _git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", env=env)
        return _git(repo, "-c", "user.name=moshpit", "-c", "user.email=moshpit@localhost", "commit-tree",
                    _git(repo, "write-tree", env=env), *(a for p in parents for a in ("-p", p)), "-m", message, env=env)


def not_plain(repo: str, before: str, after: str) -> list[str]:
    """What `after` adds or changes that is no plain test file: a link, a submodule, a file that tells git how to read
    others."""
    fields = _git(repo, "diff", "--raw", "-z", "--no-renames", before, after).split("\0")
    return [path for meta, path in zip(fields[::2], fields[1::2], strict=False)
            if meta.split()[1] not in ("100644", "100755", "000000")
            or path.rsplit("/", 1)[-1] in (".gitattributes", ".gitmodules")]


def already_on_main(repo: str, main: str, pinned: list[dict], files: dict[str, str]) -> bool:
    """Main has the new tests and scenarios already, as after a merge whose follow-up failed: the code head alone is
    what is left to merge."""
    folders = [(path, p["commit"]) for p in pinned for path in pinned_paths(p)]
    return all(_tree_of(repo, main, f) == _tree_of(repo, c, f) for f, c in folders) and all(
        _tree_of(repo, main, path).endswith(_git(repo, "hash-object", "--stdin", data=text))
        for path, text in files.items())


def test_task_of(conn: sqlite3.Connection, pid: str, change_id: str) -> str:
    return conn.execute("SELECT test_task FROM scenario_change WHERE project_id = ? AND id = ?",
                        (pid, change_id)).fetchone()["test_task"]


def record_merged(conn: sqlite3.Connection, project: dict, tid: str, pinned: list[dict] | None) -> None:
    """After the merge that carried the changes: the item's scenarios are the new ones."""
    pid = project["id"]
    for p in pinned or []:
        if not p["item"]:
            conn.execute("UPDATE scenario_change SET status = 'merged' WHERE project_id = ? AND id = ?", (pid, p["id"]))
            audit.record(conn, pid, "changed project tests", "task", tid, {"change": p["id"], "files": p["named"]},
                         actor_type="moshpit", actor_id="moshpit")
            continue
        s = acceptance.get_set(conn, pid, p["item"])
        assert s  # the merge commit was made from it
        scenarios = _applied(s["scenarios"], p["changes"])
        conn.execute("UPDATE scenario_set SET scenarios = ?, status = ?, updated_at = ? WHERE project_id = ? AND item_id = ?",
                     (json.dumps(scenarios), "approved" if scenarios else "skipped", db.now(), pid, p["item"]))
        conn.execute("UPDATE scenario_change SET status = 'merged' WHERE project_id = ? AND id = ?", (pid, p["id"]))
        audit.record(conn, pid, "changed scenarios", "scenarios", p["item"], {"change": p["id"], "task": tid},
                     actor_type="moshpit", actor_id="moshpit")


def _tests_in(repo: str, commit: str, path: str) -> dict[str, str]:
    """The test functions of a Python file at `commit`, by name, with the blocks each is in: a test put under an `if`
    changes too. A file that is not Python text has one entry, its blob."""
    r = gitsafe.run(repo, "cat-file", "blob", f"{commit}:{path}", cwd=repo)
    if r.returncode != 0:
        return {}
    try:
        tree = ast.parse(r.stdout)
    except (SyntaxError, ValueError):
        return {"(not read as Python)": r.stdout}
    found: dict[str, str] = {}
    for prefix, scope, around in [("", tree, ""), *_classes(tree)]:
        for n, blocks in _functions(scope, around):
            if n.name.startswith("test_"):  # two of one name, as in the branches of an `if`: both count
                found[f"{prefix}{n.name}"] = found.get(f"{prefix}{n.name}", "") + blocks + ast.dump(n)
    return found


def _classes(node: ast.AST, blocks: str = "") -> Iterator[tuple[str, ast.ClassDef, str]]:
    """Every class of a module, as (its prefix in a test name, the class, the text of the blocks around it and
    its decorators: a skip mark on a class changes its tests."""
    for field, value in ast.iter_fields(node):
        here = blocks if isinstance(node, ast.Module | ast.ClassDef) else blocks + _head(node) + field
        for child in value if isinstance(value, list) else [value]:
            inside = here
            if isinstance(child, ast.ClassDef):
                inside += "".join(map(ast.dump, child.decorator_list))
                yield f"{child.name}.", child, inside
            if isinstance(child, ast.stmt | ast.excepthandler | ast.match_case):
                yield from _classes(child, inside)


def _functions(node: ast.AST, blocks: str = "") -> Iterator[tuple[ast.FunctionDef | ast.AsyncFunctionDef, str]]:
    """The functions of a module or class, also those inside `if`, `try`, `with` or a loop, each with a text of the
    blocks around it. What a class or a function holds is its own."""
    for field, value in ast.iter_fields(node):
        here = blocks if isinstance(node, ast.Module | ast.ClassDef) else blocks + _head(node) + field
        for child in value if isinstance(value, list) else [value]:
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                yield child, here
            elif isinstance(child, ast.stmt | ast.excepthandler | ast.match_case) and not isinstance(child, ast.ClassDef):
                yield from _functions(child, here)


def _head(node: ast.AST) -> str:
    """What decides whether a block runs: its condition and the like, without the statements in it."""
    parts = [x for _, v in ast.iter_fields(node) for x in (v if isinstance(v, list) else [v])
             if isinstance(x, ast.AST) and not isinstance(x, ast.stmt | ast.excepthandler | ast.match_case)]
    return type(node).__name__ + "".join(map(ast.dump, parts))


def beyond(repo: str, main: str, where: str | list[str], commit: str, ids: list[str], named: list[str]) -> dict:
    """What the new tests change under `where` (an item, or project files): `files`, removed first, and `others`, the test
    functions that change and belong to no named scenario. Against the commit the test task started from, so it reads the
    same after the merge."""
    if isinstance(where, str):
        where = [f"tests/acceptance/{where}/"]
    base = _git(repo, "merge-base", main, commit)
    listed = _git(repo, "diff", "--name-status", "--no-renames", "-z", base, commit, "--", *where).split("\0")
    words = {"D": "removed", "A": "added"}
    found = sorted(((words.get(k, "changed"), path) for k, path in zip(listed[::2], listed[1::2], strict=False)),
                   key=lambda f: (f[0] != "removed", f[1]))
    others = []
    for _, path in found:
        if not path.endswith(".py"):
            continue
        old, new = _tests_in(repo, base, path), _tests_in(repo, commit, path)
        for name in sorted(old.keys() | new.keys()):
            if old.get(name) == new.get(name) or acceptance.scenario_of(ids, name.rpartition(".")[2]) in named:
                continue
            what = "removed" if name not in new else "added" if name not in old else "changed"
            others.append(f"{path}: {name} ({what})")
    return {"files": [f"{what} {path}" for what, path in found], "others": others}


def withdraw(conn: sqlite3.Connection, bus: object, pid: str, change_id: str) -> str | None:
    """End a change that is not merged, inside the caller's transaction. Returns the test task that had it and is to
    undo its tests, else None."""
    r = conn.execute("SELECT item_id, scenarios, status, test_task, approval_id FROM scenario_change WHERE project_id = ? AND id = ?",
                     (pid, change_id)).fetchone()
    if not r or r["status"] not in ("proposed", "approved"):
        raise GateError(409, "NOT_OPEN", f"{change_id[:40]} is not an open change")
    conn.execute("UPDATE scenario_change SET status = 'withdrawn' WHERE project_id = ? AND id = ?", (pid, change_id))
    audit.record(conn, pid, "withdrawn scenario change", "scenarios", r["item_id"], {"change": change_id})
    if r["status"] == "proposed":
        for a in approvals.withdraw_change_gate(conn, pid, r["approval_id"], note=f"{change_id} is withdrawn"):
            db.after_commit(lambda a=a: approvals.publish(bus, "decided", a))
        return None
    where = f"tests/acceptance/{r['item_id']}/" if r["item_id"] else ", ".join(paths("", json.loads(r["scenarios"])))
    conn.execute("UPDATE task SET description = COALESCE(description, '') || ? WHERE project_id = ? AND id = ?",
                 (f"\n\n{change_id} is withdrawn: undo your changes in {where}, so that it is as it is on main.",
                  pid, r["test_task"]))
    return r["test_task"]


def open_of(conn: sqlite3.Connection, pid: str, code_task: str) -> list[str]:
    return [r["id"] for r in conn.execute(f"SELECT id FROM scenario_change WHERE project_id = ? AND code_task = ? AND {OPEN}",
                                          (pid, code_task)).fetchall()]


def writes_new_tests(conn: sqlite3.Connection, pid: str, tid: str) -> bool:
    """The task writes the new tests of an open change: they need the code, so the project tests are not run on it."""
    return conn.execute(f"SELECT 1 FROM scenario_change WHERE project_id = ? AND test_task = ? AND {OPEN}",
                        (pid, tid)).fetchone() is not None


# a line that reports a failure: pytest's short summary, or a frame of a Python traceback
FAILURE = re.compile(r'^(?:(?:FAILED|ERROR)\s[^\n]*?|\s*File "[^"\n]*?)tests/acceptance/([A-Za-z0-9-]+)/', re.M)


def hint(conn: sqlite3.Connection, pid: str, task: dict, log: str) -> str:
    """What to say when the project tests fail in the tests of an earlier item ("" otherwise)."""
    for item in dict.fromkeys(FAILURE.findall(log)):
        s = acceptance.get_set(conn, pid, item)
        if item == task.get("item_id") or not s or s["status"] != "approved":
            continue
        if open_ := conn.execute(f"SELECT id, test_task FROM scenario_change WHERE project_id = ? AND item_id = ? AND {OPEN}",
                                 (pid, item)).fetchone():
            return (f"A test in tests/acceptance/{item}/ fails, and a change of its scenarios is open ({open_['id']}). If "
                    f"the new test is wrong, its writer is test task {open_['test_task']}.")
        return (f"A test in tests/acceptance/{item}/ fails. It belongs to an earlier item: do not change it. If the "
                "change of behaviour is wanted, the lead orders it with moshpit_scenario_change (task "
                f"{task['id']}, item {item}).")
    return ""
