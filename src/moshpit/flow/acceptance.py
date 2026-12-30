"""Outcome review: acceptance scenarios first, test evidence as the demo.

Flow per roadmap item, after its spec is approved: the po-agent writes Given/When/Then scenarios
(moshpit_scenarios_write) -> a `spec` gate with payload {kind: "scenarios", item_id, path, uncovered, ...}
-> on approval a test task for the test-agent (owns tests/acceptance/<item>) -> the merge check of the item's
builder tasks runs the acceptance tests and keeps evidence per scenario.
While the test task is in review with an approved commit, that check takes its branch in, and the code merges first.

project.yaml: `acceptance: false` switches the flow off; `acceptance_command` offers a command, which runs only after
the operator accepted it (moshpit.commands). Without one, the runner of the accepted test command runs the item's
tests when that command is a pytest or unittest call; otherwise the check waits (see default_command). Placeholders: {item},
{results} (JUnit XML file to write), {evidence} (folder for traces, screenshots, videos). The same values
are in the env as MOSHPIT_ITEM, MOSHPIT_RESULTS and MOSHPIT_EVIDENCE_DIR. A test is matched to a scenario by name:
`test_<scenario id>` (a scenario id like S1 matches test_s1, test_s1_adds_item, not test_s10); one test counts for one
scenario. A scenario passes only when its tests are in the results file and all of them passed: the exit code alone
passes nothing, a skipped test makes it "not-run", and so does a viewport without a result when the test ids name
viewports. Evidence files
(png/jpg screenshots, webm/mp4 videos, *trace*.zip traces) whose path names the scenario are kept.

The run sets MOSHPIT_VIEWPORTS (default "phone,desktop"; project.yaml `acceptance_viewports: [phone, tablet,
desktop]`) and MOSHPIT_VIEWPORT_SIZES ("phone=390x844,tablet=820x1180,desktop=1440x900"). Tests parametrize over them
(the test id has the viewport, e.g. test_s1_adds[phone]); a scenario fails when any viewport fails, and the message names
the viewport. Evidence whose path names a viewport is kept as <viewport>--<file> and shown grouped by viewport.

Evidence layout: <data_dir>/evidence/<project>/<item>/<scenario>/<run>/{result.json, files}. Only the newest run
of a scenario is kept, plus every failing run.
"""

import json
import logging
import os
import re
import shlex
import secrets
import shutil
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, UTC
from pathlib import Path
from typing import BinaryIO, cast
from urllib.parse import quote

import yaml

from moshpit import audit, commands, db, gitsafe, sandbox, stops
from moshpit.flow import hygiene, order, retry, reviewed, unittest_runner
from moshpit.flow.gitio import REPO_LOCK, commit_paths, restore_file, snapshot
from moshpit.gates.errors import GateError
from moshpit.privacy import scrub_paths
from moshpit.safe_read import (
    FileMissing,
    NotARegularFile,
    ReadError,
    open_safe,
    open_under,
    read_bytes_safe,
    read_text_safe,
    rmtree_under,
    write_bytes_under,
)

log = logging.getLogger(__name__)

MAX_RESULTS_BYTES = 5_000_000
MAX_EVIDENCE_BYTES = 512 * 1024 * 1024  # one file of evidence (a video is the biggest)
PYTEST_ARGS = ["tests/acceptance/{item}", "-q", "--junitxml={results}"]
NO_COMMAND = ('moshpit cannot tell how to run the acceptance tests: your test command "{}" is not a plain pytest or unittest command.'
              " Add acceptance_command to .moshpit/project.yaml, sync, and accept it under 'Commands to review' on the project"
              " home page")
UNITTEST_RUNNER = "<moshpit unittest runner>"  # stands for the copy of the runner a run makes; no typed line can hold `<`
PROTECTED = (".moshpit/scenarios/", "tests/acceptance/")
STEERS_RE = re.compile(r"(tests/)?(conftest\.py|\.?pytest\.(ini|toml)|tox\.ini|setup\.cfg|pyproject\.toml)"
                       r"|(pytest|unittest)(\.py|/__(init|main)__\.py)?|tests/__init__\.py")
WRITERS = ("po-agent", "test-agent")
PO_WAITS = "po-agent waits for a person"  # audit actions
PO_GAVE_UP = "po-agent gave up"
FLOW_STARTED = "acceptance flow started"
ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,19}$")
CRITERION_RE = re.compile(r"^\s*(\d+)[.)]\s+\S", re.M)
KINDS = {"screenshot": (".png", ".jpg", ".jpeg"), "video": (".webm", ".mp4")}
MEDIA_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webm": "video/webm",
               ".mp4": "video/mp4", ".zip": "application/zip"}  # the only files that are served: KINDS and traces
LOG_TAIL = 4000
SEG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")  # item, scenario and run in an evidence url
MAX_SCENARIOS, MAX_TITLE, MAX_TEXT, MAX_NOTE = 40, 200, 2000, 4000
KEEP_FAILED = 5          # failing runs kept per scenario, besides the newest run
YOUNG_S = 600            # a run folder without result.json younger than this is a run in progress
VIEWPORT_SIZES = {"phone": "390x844", "tablet": "820x1180", "desktop": "1440x900"}
DEFAULT_VIEWPORTS = ["phone", "desktop"]
VIEWPORT_RE = re.compile(r"(?<![a-z0-9])(phone|tablet|desktop)(?![a-z0-9])")


# the command ------------------------------------------------------------------------------------

_UV_FLAGS = ("--frozen", "--locked", "--no-sync", "--all-extras", "--all-groups")
_UV_VALUES = ("--extra", "--group", "--with")


def _program_at(argv: list[str]) -> int | None:
    """Where the program of `argv` is: the first word, or the one after `uv run` and its known options."""
    at = 0
    if argv[:2] == ["uv", "run"]:
        at = 2
        while at < len(argv) and argv[at].startswith("-"):
            if argv[at] in _UV_VALUES:
                at += 2
            elif argv[at] in _UV_FLAGS:
                at += 1
            else:
                return None
    return at if at < len(argv) else None


def _runs_module(argv: list[str], at: int, module: str) -> bool:
    """`argv[at]` is a Python that is asked for `-m <module>`."""
    return bool(re.fullmatch(r"python(3(\.\d+)?)?", Path(argv[at]).name)) and argv[at + 1:at + 3] == ["-m", module]


def _pytest_prefix(argv: list[str]) -> list[str] | None:
    """The leading words of `argv` that start pytest, or None when it is not plainly a pytest call."""
    at = _program_at(argv)
    if at is None:
        return None
    if Path(argv[at]).name == "pytest":
        return argv[:at + 1]
    return argv[:at + 3] if _runs_module(argv, at, "pytest") else None


def _unittest_python(argv: list[str]) -> list[str] | None:
    """The leading words of `argv` up to its Python, or None when it is not plainly a unittest call."""
    at = _program_at(argv)
    return None if at is None or not _runs_module(argv, at, "unittest") else argv[:at + 1]


def default_command(test: list[str]) -> list[str] | None:
    """The acceptance command of a project that names none: the runner of its accepted test command, on the item's
    tests. pytest runs them itself; unittest cannot write results, so its Python gets moshpit's runner. None for any
    other command: nothing is guessed."""
    if runner := _pytest_prefix(test):
        return [*runner, *PYTEST_ARGS]
    if python := _unittest_python(test):
        return [*python, UNITTEST_RUNNER, "tests/acceptance/{item}", "{results}"]
    return None


def writing_guide(conn, task: dict) -> str | None:
    """How the test-agent writes the tests of its test task, else None. It depends on what will run them, so it is read
    at each start: the test command may be accepted after the task was made."""
    pid, item = task["project_id"], task.get("item_id")
    s = get_set(conn, pid, item) if task.get("role_id") == "test-agent" and item else None
    if not s or s["test_task_id"] != task["id"] or not s["scenarios"]:
        return None
    test = commands.get(conn, pid, "test")
    own = commands.get(conn, pid, "acceptance") is not None or commands.waiting(conn, pid, "acceptance") is not None
    ui = ("Use Playwright (Python) for a user interface, or httpx/requests where the product has no UI. Test through "
          "the user interface or the public API only. For a UI, run every test at each viewport in the env var "
          "MOSHPIT_VIEWPORTS (for example phone,desktop; sizes in MOSHPIT_VIEWPORT_SIZES, like phone=390x844): ")
    if test and not own and _unittest_python(test):
        return ("This project uses unittest, not pytest, and this replaces what the task text says about pytest: write "
                "unittest.TestCase classes in files named test_*.py. "
                "A test method returns nothing; an async test needs IsolatedAsyncioTestCase (or the project's "
                f"async plug-in). {ui}one `with self.subTest(viewport=...)` for each.")
    return f"{ui}parametrize with a fixture so the test id has the viewport, e.g. test_s1_adds[phone]."


def no_command(test: list[str]) -> str:
    """NO_COMMAND naming the test command, as the person wrote it."""
    return NO_COMMAND.format(test[2] if test[:2] == ["sh", "-c"] and len(test) > 2 else shlex.join(test))


# the codes of a merge request that waits for a command, as long as command_wait says something is missing
COMMAND_WAITS = ("NO_ACCEPTANCE_COMMAND", "COMMAND_NOT_ACCEPTED")
WAITS_ACTION = "auto merge request waits"  # the audit row of a merge request that waits; nothing failed


def waiting_tasks(conn, pid: str) -> list[str]:
    """The tasks in review whose newest step is a merge request refused for a command."""
    out = []
    for r in conn.execute("SELECT id FROM task WHERE project_id = ? AND status = 'review' ORDER BY rowid", (pid,)).fetchall():
        last = conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND object_type = 'task' AND object_id = ?"
                            " AND action IN ('changed task status', ?, 'auto merge request failed')"  # the last: old rows
                            " ORDER BY id DESC LIMIT 1", (pid, r["id"], WAITS_ACTION)).fetchone()
        if last and json.loads(last["detail"] or "{}").get("code") in COMMAND_WAITS:
            out.append(r["id"])
    return out


def items_to_check(conn, pid: str) -> list[str]:
    """The items whose approved acceptance tests still have code to check. First those with a task in review."""
    rows = conn.execute("SELECT item_id FROM scenario_set WHERE project_id = ? AND status = 'approved'"
                        " AND test_task_id IS NOT NULL ORDER BY item_id", (pid,)).fetchall()
    open_by_item = {r["item_id"]: conn.execute(OPEN_BUILDER, (pid, r["item_id"])).fetchall() for r in rows}
    return sorted((i for i, tasks in open_by_item.items() if tasks),
                  key=lambda i: all(t["status"] != "review" for t in open_by_item[i]))


# approved items with scenarios, a test task and merged code: theirs are the tests that every later merge check runs
_MERGED_ITEMS = ("SELECT s.item_id FROM scenario_set s WHERE s.project_id = ? AND s.status = 'approved' AND"
                 " s.scenarios != '[]' AND s.test_task_id IS NOT NULL AND EXISTS"
                 " (SELECT 1 FROM task t WHERE t.project_id = s.project_id AND t.item_id = s.item_id AND t.status = 'done'"
                 " AND COALESCE(t.role_id, 'backend-dev') NOT IN ('po-agent', 'test-agent')) ORDER BY s.item_id")


def command_wait(conn, project: dict) -> str | None:
    """What is missing before the acceptance tests that wait for a run can run, else None (also when the test command
    itself is missing: that has a card of its own)."""
    pid = project["id"]
    if not settings(project)["on"]:
        return None
    earlier_due = (conn.execute("SELECT 1 FROM task WHERE project_id = ? AND status = 'review'", (pid,)).fetchone()
                   and conn.execute(_MERGED_ITEMS, (pid,)).fetchone())
    if not items_to_check(conn, pid) and not earlier_due:
        return None
    test = commands.get(conn, pid, "test")
    if test is None or commands.get(conn, pid, "acceptance") is not None:
        return None
    return commands.waiting(conn, pid, "acceptance") or (None if default_command(test) else no_command(test) + ".")


# settings ---------------------------------------------------------------------------------------

def settings(project: dict) -> dict:
    """{on, offers_command, viewports} from .moshpit/project.yaml. Unreadable file: on, no command. The text of the
    command stays out: only an accepted one runs (checks.merge_commands)."""
    try:
        data = yaml.safe_load(read_text_safe(Path(project["repo_path"]) / ".moshpit" / "project.yaml")) or {}
    except (OSError, ValueError, yaml.YAMLError):
        data = {}
    on = data.get("acceptance")
    cmd = data.get("acceptance_command")
    vps = data.get("acceptance_viewports")
    vps = [v for v in vps if v in VIEWPORT_SIZES] if isinstance(vps, list) else []
    return {"on": on if isinstance(on, bool) else True,
            "offers_command": bool(str(cmd or "").strip()),  # as in mobilecheck.plan
            "viewports": vps or DEFAULT_VIEWPORTS}


def viewport_of(text: str) -> str | None:
    """The viewport a test id or an evidence path names (phone, tablet, desktop), or None."""
    m = VIEWPORT_RE.search(norm(text).replace("_", " "))
    return m.group(1) if m else None


def criteria(spec_body: str) -> list[int]:
    return sorted({int(m.group(1)) for m in CRITERION_RE.finditer(spec_body or "")})


def evidence_root(data_dir: Path | str, pid: str, item: str) -> Path:
    return Path(data_dir) / "evidence" / pid / item


def norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def matches(scenario_id: str, text: str) -> bool:
    """True when `text` (a test name or a path) names the scenario with the whole token test_<id>
    (test_s1, test_s1_adds, test_s1[chromium]; not test_s10)."""
    return bool(re.search(rf"(?<![a-z0-9])test_{re.escape(norm(scenario_id))}(?![a-z0-9])", norm(text)))


def scenario_of(ids: list[str], text: str, path: bool = False) -> str | None:
    """The one scenario a test name or an evidence path counts for. A name starts with its test, so the id named first
    counts; a path may start with the test file, so there the last one does. Of ids named at one place the longest
    (test_s1_2_adds is S1-2, not S1). The [..] part of a test id is not the name."""
    name = norm(re.sub(r"\[.*\]", "", text))
    named = [i for i in ids if matches(i, name)]

    def rank(i: str) -> tuple[int, int]:
        at = f"_{name}_".rfind if path else f"_{name}_".find
        place = at(f"_test_{norm(i)}_")
        return (place if path else -place), len(norm(i))

    return max(named, key=rank, default=None)


def viewports_named(name: str) -> set[str]:
    """The viewports a test id names in its [..] part, where the parameters of a test are."""
    m = re.search(r"\[(.*)\]", name)
    return set(VIEWPORT_RE.findall(norm(m.group(1)).replace("_", " "))) if m else set()


# scenario sets ----------------------------------------------------------------------------------

def get_set(conn, pid: str, item: str) -> dict | None:
    row = conn.execute("SELECT * FROM scenario_set WHERE project_id = ? AND item_id = ?", (pid, item)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["scenarios"], d["uncovered"], d["no_criteria"] = json.loads(d["scenarios"]), json.loads(d["uncovered"]), bool(d["no_criteria"])
    d["exempt"] = json.loads(d.get("exempt") or "[]")
    return d


def _save(conn, pid: str, item: str, **fields) -> None:
    for k in ("scenarios", "uncovered"):
        if k in fields:
            fields[k] = json.dumps(fields[k])
    if "no_criteria" in fields:
        fields["no_criteria"] = int(fields["no_criteria"])
    fields["updated_at"] = db.now()
    cols = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE scenario_set SET {cols} WHERE project_id = ? AND item_id = ?", (*fields.values(), pid, item))


OPEN_BUILDER = ("SELECT id, status FROM task WHERE project_id = ? AND item_id = ? AND status NOT IN ('done','cancelled')"
                " AND COALESCE(role_id, 'backend-dev') NOT IN ('po-agent', 'test-agent')")


def claim(conn, pid: str, item: str, status: str = "writing", note: str | None = None) -> bool:
    """Take the item for the po-agent. False when it is taken already (one start per item). Builder tasks that were
    in review before the project had the flow are exempt from the merge wait."""
    before = had_before(conn, pid)
    exempt = [r["id"] for r in conn.execute(OPEN_BUILDER, (pid, item)) if r["id"] in before]
    cur = conn.execute("INSERT OR IGNORE INTO scenario_set (project_id, item_id, status, note, exempt, updated_at)"
                       " VALUES (?,?,?,?,?,?)", (pid, item, status, note, json.dumps(exempt), db.now()))
    conn.commit()
    return cur.rowcount == 1


def had_before(conn, pid: str) -> list[str]:
    """The builder tasks that were in review when the project first had the flow (an older project). Taken down once:
    at the first call for a project with the po-agent role, before any of its builders can start."""
    row = conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND action = ? ORDER BY id LIMIT 1",
                       (pid, FLOW_STARTED)).fetchone()
    if row:
        return json.loads(row["detail"])["exempt"]
    if has_roles(conn, pid, "po-agent"):
        return []
    exempt = [] if conn.execute("SELECT 1 FROM scenario_set WHERE project_id = ?", (pid,)).fetchone() else [
        r["id"] for r in conn.execute("SELECT id FROM task WHERE project_id = ? AND status = 'review' AND"
                                      " COALESCE(role_id, 'backend-dev') NOT IN ('po-agent', 'test-agent')", (pid,))]
    audit.record(conn, pid, FLOW_STARTED, "project", pid, {"exempt": exempt}, actor_type="moshpit",
                 actor_id="moshpit")
    return exempt


def release(conn, pid: str, item: str) -> None:
    conn.execute("DELETE FROM scenario_set WHERE project_id = ? AND item_id = ? AND status = 'writing'", (pid, item))
    conn.commit()


def items_to_start(conn, pid: str) -> list[str]:
    """Items whose spec is approved, that have no scenario set yet and still have a builder task that is not done
    or cancelled (an older project does not get scenarios for finished work)."""
    return [r["item_id"] for r in conn.execute(
        "SELECT s.item_id FROM spec s WHERE s.project_id = ? AND s.status = 'approved' AND NOT EXISTS"
        " (SELECT 1 FROM scenario_set x WHERE x.project_id = s.project_id AND x.item_id = s.item_id)"
        " AND EXISTS (SELECT 1 FROM task t WHERE t.project_id = s.project_id AND t.item_id = s.item_id"
        " AND t.status NOT IN ('done','cancelled') AND COALESCE(t.role_id, 'backend-dev') NOT IN ('po-agent','test-agent'))"
        " ORDER BY s.item_id", (pid,))]


def stalled(conn, pid: str) -> list[str]:
    """Items whose scenarios the po-agent has not written (status writing)."""
    return [r["item_id"] for r in conn.execute(
        "SELECT item_id FROM scenario_set WHERE project_id = ? AND status = 'writing' ORDER BY item_id", (pid,))]


def has_roles(conn, pid: str, *roles: str) -> list[str]:
    """The roles of `roles` the project lacks (older projects copied their roles before these existed)."""
    have = {r["id"] for r in conn.execute("SELECT id FROM role WHERE project_id = ? AND status = 'active'", (pid,))}
    return [r for r in roles if r not in have]


def _missing_writer(conn, pid: str) -> str | None:
    """The role without which nothing checks an item. None for a project without the po-agent role: acceptance stays off
    there without a word. A test-agent role with no agent is not one: its test task waits for the agent."""
    if has_roles(conn, pid, "po-agent"):
        return None
    if not conn.execute("SELECT 1 FROM agent WHERE project_id = ? AND role_id = 'po-agent' AND def_status = 'active'",
                        (pid,)).fetchone():
        return "po-agent"
    return "test-agent" if has_roles(conn, pid, "test-agent") else None


# Why the code of an item with a scenario set merges without a check, for one item and for several.
_NOT_CHECKED = {
    "skipped": ("no agent had the po-agent role when it was planned",
                "no agent had the po-agent role when they were planned"),
    "no_criteria": ("the spec has no criteria", "their specs have no criteria"),
    "no_tester": ("the project had no test-agent role when its scenarios were approved",
                  "the project had no test-agent role when their scenarios were approved"),
    "waived": ("a person waived its acceptance", "a person waived their acceptance"),
}


def _never_checked(s: dict) -> str | None:
    """The key of `_NOT_CHECKED` for a set that will get no acceptance check, else None."""
    if s["status"] == "skipped":
        return "skipped"
    if s["status"] == "waived":  # a person has decided about this item: the cards say so
        return "waived"
    if s["status"] == "approved" and not s["test_task_id"]:
        return "no_criteria" if s["no_criteria"] else "no_tester"
    return None


def unchecked(conn, project: dict, item: str | None = None) -> list[dict]:
    """The lines {text, crew} about merges without an acceptance check, for the project page or, with `item`, for the merge
    card of a code task of that item. An item with a scenario set is judged by that set, whatever the crew is now.
    `crew`: adding an agent on the Crew page helps."""
    pid = project["id"]
    if not settings(project)["on"]:
        return []
    role = _missing_writer(conn, pid)
    found: dict[str, list[str]] = {}
    if item:
        if s := get_set(conn, pid, item):
            role = None
            if why := _never_checked(s):
                found[why] = [item]
    else:
        for r in conn.execute("SELECT item_id FROM scenario_set WHERE project_id = ? ORDER BY item_id", (pid,)).fetchall():
            row = get_set(conn, pid, r["item_id"])
            why = _never_checked(row) if row else None
            if why and conn.execute(OPEN_BUILDER, (pid, r["item_id"])).fetchone():
                found.setdefault(why, []).append(r["item_id"])
    if has_roles(conn, pid, "po-agent"):  # an older project: its skipped items are not news
        found.pop("skipped", None)
    out = []
    if role == "po-agent":
        out.append({"text": "Acceptance is not checked: no agent has the po-agent role.", "crew": True})
    elif role:  # the Crew page cannot pick a role the project does not have
        out.append({"text": f"Acceptance is not checked: the project has no {role} role.", "crew": False})
    for why, items in found.items():
        one, several = _NOT_CHECKED[why]
        out.append({"text": f"No acceptance check for {', '.join(items)}: {one if len(items) == 1 else several}.",
                    "crew": False})
    return out


def prompt(project: dict, item: str, spec_body: str, note: str | None = None, previous: str | None = None) -> str:
    head = [f"Acceptance scenarios for item {item} of project '{project['name']}'. You are the po-agent.",
            "", f"The approved spec of {item} (.moshpit/specs/{item}.md):", "", spec_body.strip(), ""]
    if note is not None:
        head += ["The PO rejected your scenarios. Revise the same file with moshpit_scenarios_write (send the whole "
                 "set again). The note:", "", note.strip() or "No note given. Ask the PO with moshpit_ask.", ""]
        if previous:
            head += ["Your last version:", "", previous.strip(), ""]
    head += [f"Write the scenarios with moshpit_scenarios_write (item_id {item}). Each scenario has an id (S1, S2, ...), "
             "a title, the numbers of the acceptance criteria it covers, and given, when, then. Describe what a user "
             "sees and does, not code. Cover every criterion. If the spec has no acceptance criteria, call the tool "
             "with an empty scenarios list and a note that says so; do not invent scenarios."]
    return "\n".join(head)


def render(item: str, title: str, scenarios: list[dict], uncovered: list[int], note: str | None) -> str:
    out = [f"# Acceptance scenarios for {item}: {title}", ""]
    if note:
        out += [note.strip(), ""]
    for s in scenarios:
        out += [f"## {s['id']}: {s['title']}", "", f"Covers criteria: {', '.join(map(str, s['covers'])) or 'none'}", "",
                f"- Given {s['given']}", f"- When {s['when']}", f"- Then {s['then']}", ""]
    if uncovered:
        out += [f"Criteria with no scenario: {', '.join(map(str, uncovered))}", ""]
    return "\n".join(out)


def clean_scenarios(raw, allowed: list[int]) -> list[dict]:
    if not isinstance(raw, list):
        raise GateError(422, "BAD_SCENARIOS", "scenarios must be a list")
    if len(raw) > MAX_SCENARIOS:
        raise GateError(422, "BAD_SCENARIOS", f"at most {MAX_SCENARIOS} scenarios per item")
    out, seen = [], set()
    for s in raw:
        if not isinstance(s, dict):
            raise GateError(422, "BAD_SCENARIOS", "each scenario is an object {id, title, covers, given, when, then}")
        sid = str(s.get("id", ""))
        if not ID_RE.fullmatch(sid) or norm(sid) in seen:
            raise GateError(422, "BAD_SCENARIOS", f"scenario id '{sid}': a unique id like S1 (letters, digits, -)")
        seen.add(norm(sid))
        for k in ("title", "given", "when", "then"):
            if not str(s.get(k, "")).strip():
                raise GateError(422, "BAD_SCENARIOS", f"scenario {sid} needs {k}")
            limit = MAX_TITLE if k == "title" else MAX_TEXT
            if len(str(s[k])) > limit:
                raise GateError(422, "BAD_SCENARIOS", f"scenario {sid}: {k} is longer than {limit} characters")
        covers = s.get("covers")
        if not isinstance(covers, list) or not covers or not all(isinstance(x, int) and not isinstance(x, bool) for x in covers):
            raise GateError(422, "BAD_SCENARIOS", f"scenario {sid}: covers is a list of criterion numbers from the spec")
        bad = [x for x in covers if x not in allowed]
        if bad:
            raise GateError(422, "BAD_SCENARIOS", f"scenario {sid} covers criteria {bad} that the spec does not have "
                            f"(it has {allowed})")
        out.append({"id": sid, "title": str(s["title"]).strip(), "covers": sorted(set(covers)),
                    **{k: str(s[k]).strip() for k in ("given", "when", "then")}})
    return out


def write_scenarios(conn, bus, project: dict, item: str, raw, note: str | None, *, agent_id: str):
    """Save the scenarios of an item, commit the file, and return (stored set, gate payload)."""
    pid, repo = project["id"], Path(project["repo_path"])
    cur = get_set(conn, pid, item)
    spec = conn.execute("SELECT body FROM spec WHERE project_id = ? AND item_id = ?", (pid, item)).fetchone()
    if not cur or not spec:
        raise GateError(404, "NO_SCENARIO_WORK", f"item {item} has no approved spec waiting for scenarios")
    if len(note or "") > MAX_NOTE:
        raise GateError(422, "BAD_SCENARIOS", f"note is longer than {MAX_NOTE} characters")
    if cur["status"] in ("review", "approved", "skipped", "waived"):
        raise GateError(409, "SCENARIOS_LOCKED", f"the scenarios of {item} are {cur['status']}; "
                        "they can be revised only after the PO rejects them")
    allowed = criteria(spec["body"])
    scenarios = clean_scenarios(raw, allowed)
    no_criteria = not allowed
    if no_criteria and scenarios:
        raise GateError(422, "BAD_SCENARIOS", "the spec has no acceptance criteria: send no scenarios and say so in note")
    if no_criteria and not (note or "").strip():
        raise GateError(422, "BAD_SCENARIOS", "the spec has no acceptance criteria: say so in note")
    if allowed and not scenarios:
        raise GateError(422, "BAD_SCENARIOS", f"write scenarios for criteria {allowed}")
    uncovered = sorted(set(allowed) - {c for s in scenarios for c in s["covers"]})
    title = conn.execute("SELECT title FROM roadmap_item WHERE project_id = ? AND id = ?", (pid, item)).fetchone()
    rel = f".moshpit/scenarios/{item}.md"
    text = render(item, title["title"] if title else item, scenarios, uncovered, note)
    with REPO_LOCK:  # one step: a second writer must not have its file put back to this one's older bytes
        try:
            old = snapshot(repo, rel)  # before the write: when the step fails, the file comes back as it was
        except NotARegularFile:  # a link at the name: the write replaces it, and a link is never put back
            old = None
        try:
            write_bytes_under(repo, (".moshpit", "scenarios"), f"{item}.md", text.encode())
            commit = commit_paths(repo, [rel], f"Write acceptance scenarios for {item}")
        except Exception:
            restore_file(repo, rel, old)  # the old bytes back, nothing staged; never raises
            raise
    _save(conn, pid, item, status="review", scenarios=scenarios, uncovered=uncovered, no_criteria=no_criteria,
          note=(note or "").strip() or None, path=rel)
    audit.record(conn, pid, "wrote scenarios", "scenarios", item,
                 {"count": len(scenarios), "uncovered": uncovered, "commit": commit}, actor_type="agent", actor_id=agent_id)
    conn.commit()
    return {"kind": "scenarios", "item_id": item, "path": rel, "uncovered": uncovered, "no_criteria": no_criteria,
            "note": (note or "").strip(), "scenarios": scenarios}


def is_scenarios_gate(a: dict) -> bool:
    p = a.get("payload")
    p = json.loads(p) if isinstance(p, str) else (p or {})
    return a.get("gate") == "spec" and p.get("kind") == "scenarios"


def create_test_task(conn, bus, project: dict, item: str, actor_id: str = "moshpit") -> str | None:
    """The test task of an approved scenario set: role test-agent, owns tests/acceptance/<item>. None when the project
    has no test-agent role or the set has no scenarios."""
    from moshpit.gates import tasks
    from moshpit.worktree import WorktreeManager
    pid = project["id"]
    s = get_set(conn, pid, item)
    if not s or not s["scenarios"]:
        return None
    if has_roles(conn, pid, "test-agent"):
        audit.record(conn, pid, "acceptance tests not started", "scenarios", item, {"reason": "no test-agent role"},
                     actor_type="moshpit", actor_id="moshpit")
        return None
    tid = f"T-{db.next_id(conn, pid, 'task')}"
    ids = ", ".join(x["id"] for x in s["scenarios"])
    desc = (f"Write the acceptance tests of item {item}. Scenarios: {s['path']} (read it first). Spec: "
            f".moshpit/specs/{item}.md.\n\nPut them in tests/acceptance/{item}/ and nowhere else. "
            f"One test per scenario ({ids}), named after the scenario id: "
            f"test_{norm(s['scenarios'][0]['id'])}_<what it checks>. "
            "The tests fail until the feature is built; that is expected.")
    conn.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, description, role_id, branch,"
                 " created_by, created_at, owns) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                 (pid, tid, db.new_uid(), item, "build", f"Acceptance tests for {item}", desc, "test-agent",
                  WorktreeManager.branch_for(tid), actor_id, db.now(), json.dumps([f"tests/acceptance/{item}"])))
    audit.record(conn, pid, "created task", "task", tid, {"title": f"Acceptance tests for {item}", "item": item,
                 "role": "test-agent"}, actor_type="moshpit", actor_id=actor_id)
    tasks.apply_transition(conn, pid, tid, "spec", actor_type="moshpit", actor_id=actor_id,
                           note="scenarios approved", via="acceptance")
    out = tasks.apply_transition(conn, pid, tid, "ready", actor_type="moshpit", actor_id=actor_id,
                                 note="scenarios approved", via="gate")
    order.place_first(conn, pid, tid)
    _save(conn, pid, item, test_task_id=tid)
    conn.commit()
    tasks.publish_task(bus, pid, out)
    return tid


def approved(conn, bus, project: dict, a: dict) -> dict:
    pid = project["id"]
    p = a["payload"] if isinstance(a["payload"], dict) else json.loads(a["payload"] or "{}")
    item = p["item_id"]
    cur = get_set(conn, pid, item)
    if not cur or cur["status"] != "review":  # waived, or an old gate: nothing to do
        return {"scenarios": "ignored"}
    _save(conn, pid, item, status="approved", approval_id=a["id"])
    conn.commit()
    tid = create_test_task(conn, bus, project, item)
    return {"scenarios": "approved", "test_task": tid}


# the merge wait and the scope guard -------------------------------------------------------------

def is_builder(task: dict) -> bool:
    return (task.get("role_id") or "backend-dev") not in WRITERS


def is_test_task(conn, project: dict, task: dict) -> bool:
    """The task that writes the acceptance tests of its item. Its tests need the code: they are not run on its branch
    alone, it merges after the code, and its merge check is its test result."""
    s = get_set(conn, project["id"], task["item_id"]) if task.get("item_id") and settings(project)["on"] else None
    return s is not None and s["test_task_id"] == task["id"]


def tests_in_review(conn, project: dict) -> list[dict]:
    """The test tasks of the project's items that are in review."""
    rows = conn.execute("SELECT id, item_id FROM task WHERE project_id = ? AND status = 'review' AND role_id ="
                        " 'test-agent'", (project["id"],)).fetchall()
    return [dict(r) for r in rows if is_test_task(conn, project, dict(r))]


def tests_to_merge(conn, project: dict) -> list[str]:
    """Test tasks in review whose approved commit waits for nothing and has had no merge gate yet."""
    out = []
    for task in tests_in_review(conn, project):
        if merge_wait(conn, project, task):
            continue
        head = reviewed_commit(conn, project, task["id"])
        if head and not conn.execute("SELECT 1 FROM approval WHERE project_id = ? AND task_id = ? AND gate = 'merge'"
                                     " AND json_extract(payload, '$.head') = ?",
                                     (project["id"], task["id"], head)).fetchone():
            out.append(task["id"])
    return out


def tests_to_retry(conn, project: dict) -> list[str]:
    """Test tasks stuck because their tests fail on the merged code, when code of the item was merged after that."""
    pid = project["id"]
    moved = ("SELECT MAX(e.id) FROM audit_event e JOIN task t ON t.project_id = e.project_id AND t.id = e.object_id"
             " WHERE e.project_id = ? AND e.object_type = 'task' AND e.action = 'changed task status'"
             " AND json_extract(e.detail, '$.to') = ? AND ")
    out = []
    for r in conn.execute("SELECT id, item_id FROM task WHERE project_id = ? AND status = 'stuck' AND role_id ="
                          " 'test-agent'", (pid,)).fetchall():
        task = dict(r)
        if not retry.tests_red(conn, pid, task["id"]) or not is_test_task(conn, project, task) or merge_wait(conn, project, task):
            continue
        stuck = conn.execute(moved + "t.id = ?", (pid, "stuck", task["id"])).fetchone()[0]
        code = conn.execute(moved + "t.item_id = ? AND t.id != ?", (pid, "done", task["item_id"], task["id"])).fetchone()[0]
        if code and code > stuck:
            out.append(task["id"])
    return out


def merge_wait(conn, project: dict, task: dict) -> str | None:
    """Why a task cannot be merged yet, or None: a builder task waits for the tests, the test task for the code."""
    item = task.get("item_id")
    if is_test_task(conn, project, task):
        code = conn.execute(OPEN_BUILDER, (project["id"], item)).fetchall()
        if not code:
            if conn.execute("SELECT 1 FROM task WHERE project_id = ? AND item_id = ? AND status = 'done' AND"
                            " COALESCE(role_id, 'backend-dev') NOT IN ('po-agent', 'test-agent')",
                            (project["id"], item)).fetchone():
                return None
            return f"no code task of {item} was merged, so the acceptance tests wait for a new code task"
        return ("the acceptance tests merge after the code; waiting for "
                + ", ".join(f"{r['id']} ({r['status']})" for r in code))
    if not item or not is_builder(task) or not settings(project)["on"]:
        return None
    s = get_set(conn, project["id"], item)
    if not s:  # not claimed yet: the scenarios of an approved spec are still to come
        spec = conn.execute("SELECT 1 FROM spec WHERE project_id = ? AND item_id = ? AND status = 'approved'",
                            (project["id"], item)).fetchone()
        if spec and not has_roles(conn, project["id"], "po-agent") and task["id"] not in had_before(conn, project["id"]):
            return f"the acceptance scenarios of {item} are not written yet"
        return None
    if s["status"] in ("skipped", "waived") or task["id"] in s["exempt"]:
        return None
    if s["status"] in ("writing", "review"):
        return f"the acceptance scenarios of {item} are not approved yet"
    if s["test_task_id"]:
        row = conn.execute("SELECT status FROM task WHERE project_id = ? AND id = ?",
                           (project["id"], s["test_task_id"])).fetchone()
        if row and row["status"] == "cancelled":
            return (f"the test task {s['test_task_id']} of {item} was cancelled, so the acceptance tests will not be "
                    f"written. A person can merge without the check (on the home page) or ask for new tests")
        if row and row["status"] != "done" and not reviewed_commit(conn, project, s["test_task_id"]):
            return f"acceptance tests not written yet (task {s['test_task_id']} is {row['status']})"
    return None


def reviewed_commit(conn, project: dict, tid: str) -> str | None:
    """The head of the branch of a task in review, when its latest review approved exactly that commit; else None. Tests
    that fail on the merged code count too: the new code is checked with them."""
    pid = project["id"]
    t = conn.execute("SELECT status, branch FROM task WHERE project_id = ? AND id = ?", (pid, tid)).fetchone()
    if not t or t["status"] != "review" and not retry.tests_red(conn, pid, tid):
        return None
    r = conn.execute("SELECT verdict, run_id FROM review WHERE project_id = ? AND task_id = ? ORDER BY rowid DESC LIMIT 1",
                     (pid, tid)).fetchone()
    if not r or r["verdict"] != "approve" or not reviewed.approved(conn, pid, tid):  # sent back since: a new round
        return None
    head = gitsafe.branch_sha(project["repo_path"], t["branch"])
    run = r["run_id"]
    while run:  # a reviewer that went on in a new run (handoff, resume) started the review in an earlier one
        started = conn.execute("SELECT json_extract(detail, '$.commit') AS sha FROM audit_event WHERE project_id = ?"
                               " AND object_type = 'task' AND object_id = ? AND action = 'started review'"
                               " AND json_extract(detail, '$.run') = ?", (pid, tid, run)).fetchone()
        if started:
            return head if started["sha"] == head else None
        before = conn.execute("SELECT COALESCE(handoff_from, resumed_from) AS id FROM run WHERE project_id = ?"
                              " AND id = ?", (pid, run)).fetchone()
        run = before["id"] if before else None
    return None


def tests_changed(conn, project: dict, task: dict, tests: dict | None) -> str | None:
    """Why the tests a merge gate was checked with (`tests`: {task, commit}) are no longer the tests of the item, or
    None. Once the test task is merged, main must hold the same tests."""
    s = get_set(conn, project["id"], task["item_id"]) if tests else None  # a gate with tests has an item
    if not tests or not s or s["status"] != "approved":
        return None
    repo, tid, commit = project["repo_path"], tests["task"], tests["commit"]
    t = conn.execute("SELECT status, branch FROM task WHERE project_id = ? AND id = ?", (project["id"], tid)).fetchone()
    if t and t["status"] == "done":
        main = gitsafe.branch_sha(repo, project["main_branch"])
        same = gitsafe.run(repo, "diff", "--quiet", main, commit, "--", f"tests/acceptance/{s['item_id']}").returncode == 0
    else:
        same = bool(t) and (t["status"] == "review" or retry.tests_red(conn, project["id"], tid)) and gitsafe.branch_sha(repo, t["branch"]) == commit
    return None if same else f"the acceptance tests of task {tid} changed since this merge was checked"


def steers_tests(repo: str, base: str, branch: str, merged: tuple[str, ...] = ()) -> list[str]:
    """Files the branch changes outside tests/acceptance that can change how those tests run: a conftest.py or a
    pytest settings file in the root or in tests/, tests/__init__.py, and a root module that stands in for pytest or
    unittest. `merged`: the paths the merge changes in base. With two merge bases the branch's own diff compares with
    one of them and can leave out a file that the merge changes, so both are read."""
    out = gitsafe.run(repo, "diff", "--name-only", "--no-renames", "-z", f"{base}...{branch}", text=False,
                      check=True).stdout.decode("utf-8", "replace").split("\0")
    return [hygiene.shown(f) for f in dict.fromkeys([*out, *merged]) if STEERS_RE.fullmatch(f)]


def outside_tests(repo: str, base: str, commit: str) -> list[str]:
    """Files the commit of the test task changes outside tests/acceptance: the merge check of a code task has them,
    its merge does not."""
    out = gitsafe.run(repo, "diff", "--name-only", "--no-renames", "-z", f"{base}...{commit}", text=False,
                      check=True).stdout.decode("utf-8", "replace").split("\0")
    return [hygiene.shown(f) for f in out if f and not f.startswith("tests/acceptance/")]


def protected_files(repo: str, base: str, branch: str) -> list[str]:
    """Files the branch changes under a protected folder. -z keeps odd names whole; --no-renames lists both sides of
    a rename, so moving a file out of tests/acceptance is seen."""
    out = gitsafe.run(repo, "diff", "--name-only", "--no-renames", "-z", f"{base}...{branch}", text=False,
                      check=True).stdout.decode("utf-8", "replace").split("\0")
    return [f for f in out if f.startswith(PROTECTED)]


def should_run(conn, project: dict, task: dict) -> dict | None:
    """What the merge check of this task runs: {item, scenarios, pid, extra, ...}, or None; checks.merge_commands adds
    the command. Call it while holding
    the flow's merge lock. It runs for a builder task when the item has approved scenarios and a test task, unless
    another builder task of the item is still unfinished (spec, ready, building or stuck): that one runs it later.
    Other tasks of the item that are finished (in review) are merged into the scratch tree too, so two finished
    tasks checked together both see the whole feature. `extra` lists their branches.
    It runs for the test task too, on main with its branch: the code is on main by then (merge_wait)."""
    item, pid = task.get("item_id"), project["id"]
    st = settings(project)
    last = is_test_task(conn, project, task)
    if not item or not st["on"] or not (last or is_builder(task)):
        return None
    s = get_set(conn, pid, item)
    if not s or s["status"] != "approved" or not s["scenarios"] or not s["test_task_id"]:
        return None
    spec = {"item": item, "offers_command": st["offers_command"], "scenarios": s["scenarios"], "pid": pid, "extra": [],
            "tests": None, "viewports": st["viewports"]}
    if last:
        return spec
    others = [r for r in conn.execute(OPEN_BUILDER + " AND id != ?", (pid, item, task["id"]))]
    if any(r["status"] != "review" for r in others):
        return None
    extra = [conn.execute("SELECT branch FROM task WHERE project_id = ? AND id = ?", (pid, r["id"])).fetchone()["branch"]
             for r in others]
    commit = reviewed_commit(conn, project, s["test_task_id"])  # not merged yet: its branch is checked together
    tests = {"task": s["test_task_id"], "commit": commit} if commit else None
    return spec | {"extra": extra, "tests": tests}


def not_due_line(conn, project: dict, task: dict, ran: list[dict]) -> dict | None:
    """The line of the merge card for the task's own item when it has approved tests and none ran: they are not due
    while another code task of the item is unfinished. `waiting`: the builder tasks of the item that are not merged
    yet, in any status, so a task in review is named and the card does not claim no open task builds the item."""
    item = task.get("item_id")
    if not item or not settings(project)["on"] or any(r["item"] == item for r in ran):
        return None
    s = get_set(conn, project["id"], item)
    if not s or s["status"] != "approved" or not s["scenarios"] or not s["test_task_id"]:
        return None
    waiting = [r["id"] for r in conn.execute(OPEN_BUILDER + " AND id != ?", (project["id"], item, task["id"]))]
    return {"item": item, "passed": 0, "total": len(s["scenarios"]), "waiting": waiting}


def own_tests(project: dict, task: dict) -> str | None:
    """The one folder of acceptance tests a test-agent task may change ("" when it has no item), else None."""
    if not settings(project)["on"] or task.get("role_id") != "test-agent":
        return None
    return f"tests/acceptance/{task['item_id']}/" if task.get("item_id") else ""


def earlier_items(conn, project: dict, task: dict, main_sha: str, own: dict | None = None) -> list[dict]:
    """The specs (as `should_run` gives them) of the items whose acceptance tests are on main: the merge check of every
    code and test task runs them too, so later work cannot break them unseen. An item counts when its scenarios are
    approved, code of it was merged and `main_sha` holds its tests. `own`: what `should_run` gave for the task; its
    item is not run a second time.
    Refused when the tests of such an item are gone from main after its test task put them there: nothing would check
    it."""
    st = settings(project)
    if not st["on"] or not (is_builder(task) or is_test_task(conn, project, task)):
        return []
    pid = project["id"]
    out = []
    for r in conn.execute(_MERGED_ITEMS, (pid,)).fetchall():
        item = r["item_id"]
        if own and item == own["item"]:
            continue
        s = cast(dict, get_set(conn, pid, item))  # never None: the query above reads the same table
        held = gitsafe.run(project["repo_path"], "ls-tree", main_sha, "--", f"tests/acceptance/{item}", check=True)
        if not held.stdout:  # a git that fails raises above: it never reads as "no tests"
            if conn.execute("SELECT 1 FROM task WHERE project_id = ? AND id = ? AND status = 'done'",
                            (pid, s["test_task_id"])).fetchone():
                raise GateError(409, "ACCEPTANCE_MISSING", f"the acceptance tests of {item} are not on "
                                f"{project['main_branch']} any more (tests/acceptance/{item}/), so it cannot be "
                                f"checked. Bring them back, or waive the acceptance of {item}.")
        else:
            out.append({"item": item, "offers_command": st["offers_command"], "scenarios": s["scenarios"], "pid": pid,
                        "viewports": st["viewports"], "earlier": True})
    return out


# running ----------------------------------------------------------------------------------------

def _stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f") + secrets.token_hex(2)


def _read_junit(path: Path) -> list[dict]:
    """[{name, outcome}] with outcome pass, fail or skip. The file is in a dir the command wrote: it is read with
    O_NOFOLLOW from a regular file of a bounded size. Missing or not XML: []. A link, a FIFO or a file that is too big
    raises a ReadError (a refusal, not "no results")."""
    try:
        raw = read_bytes_safe(path, max_bytes=MAX_RESULTS_BYTES)
    except FileMissing:
        return []
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return []
    out = []
    for tc in root.iter("testcase"):
        kids = {k.tag for k in tc}
        outcome = "fail" if kids & {"failure", "error"} else ("skip" if "skipped" in kids else "pass")
        msg = next((k.get("message") or (k.text or "") for k in tc if k.tag in ("failure", "error")), "")
        out.append({"name": tc.get("name", ""), "outcome": outcome, "message": msg[:500]})
    return out


def run(project: dict, spec: dict, worktree: Path | str, data_dir: Path | str, *, task_id: str, commit: str | None,
        timeout: int) -> dict:
    """Run the acceptance command in `worktree`, store per-scenario results and evidence, prune old runs.
    Returns {ok, scenarios: [{id, outcome, message}], log_tail}. Blocking.
    The runs of an earlier item (`spec["earlier"]`) are kept apart: they check a branch that is not merged, so they are
    not the item's own result."""
    item, pid = spec["item"], spec["pid"]
    stamp = _stamp()
    # Outside the data dir: the sandbox hides that, and the command needs to write its results and evidence here.
    tmp = Path(tempfile.mkdtemp(prefix=f"moshpit-acceptance-{stamp}-"))
    out_dir, results = tmp / "out", tmp / "results.xml"
    out_dir.mkdir(parents=True, exist_ok=True)
    command = spec["command"]
    if UNITTEST_RUNNER in command:  # a fresh copy for each run: the tests can write in this folder
        own = shutil.copyfile(unittest_runner.__file__, tmp / "moshpit_unittest_runner.py")
        command = [str(own) if word == UNITTEST_RUNNER else word for word in command]
    try:
        cmd = commands.substitute(command, {"item": item, "results": str(results), "evidence": str(out_dir)})
    except commands.CommandError as e:  # an odd temp folder (an item id is always a plain word): not the builder's to fix
        shutil.rmtree(tmp, ignore_errors=True)
        fix = (" Set TMPDIR to a folder with only letters, digits, _ . / and - in its path, then restart moshpit."
               if e.code == "UNSAFE_VALUE" else "")
        raise GateError(409, e.code, f"The acceptance command cannot run: {e.message}.{fix}") from None
    vps = spec.get("viewports") or DEFAULT_VIEWPORTS
    env = {"MOSHPIT_ITEM": item, "MOSHPIT_RESULTS": str(results), "MOSHPIT_EVIDENCE_DIR": str(out_dir),
           "MOSHPIT_VIEWPORTS": ",".join(vps),
           "MOSHPIT_VIEWPORT_SIZES": ",".join(f"{v}={VIEWPORT_SIZES[v]}" for v in vps)}
    code, text = _run_group(cmd, worktree, env, timeout, data_dir=data_dir, rw=[tmp], repo=project.get("repo_path"))
    wrote = results.is_file()
    problem = None
    try:
        cases = _read_junit(results)
    except ReadError as e:
        log.warning("the acceptance results were refused: %s", e)
        cases, problem = [], "the acceptance results were refused (see the server log)"
    if problem is None and out_dir.is_symlink():
        problem = "the acceptance evidence dir was replaced by a symlink: nothing is taken from it"
    found = []
    ids = [sc["id"] for sc in spec["scenarios"]]
    for sc in spec["scenarios"]:
        mine = [c for c in cases if scenario_of(ids, c["name"]) == sc["id"]]
        untested = False  # it failed without a test of it having run: the builder cannot change the tests
        if problem:
            outcome, msg = "fail", problem
        elif mine:
            bad = next((c for c in mine if c["outcome"] == "fail"), None)
            skipped = sum(c["outcome"] == "skip" for c in mine)
            named = set().union(*(viewports_named(c["name"]) for c in mine))  # none: a test with no user interface
            missing = [v for v in vps if v not in named] if named else []
            outcome, msg = "pass", ""
            if bad:
                outcome, msg = "fail", bad["message"]
                if viewport_of(bad["name"]):
                    msg = f"[{viewport_of(bad['name'])}] {msg}"
            elif skipped:
                outcome, msg = "not-run", f"tests skipped: {skipped} of {len(mine)}"
            elif missing:
                outcome, msg = "not-run", f"no test result at: {', '.join(missing)}"
        elif cases:
            outcome, msg = "fail", f"no test named test_{norm(sc['id'])} found"
            # a test file that did not load fails too; without pytest, a file written for it has no test to run
            untested = not any(c["outcome"] == "fail" and "No module named 'pytest'" not in c["message"] for c in cases)
        elif code == 5 and wrote:  # pytest and the unittest runner: no test was found
            outcome, untested = "fail", True
            msg = f"no test found in tests/acceptance/{item}/"
        elif code == 0:  # no result says nothing ran: never a pass
            outcome, untested = "fail", True
            msg = f"no test result for test_{norm(sc['id'])}: the command must write JUnit XML to {{results}}"
        else:
            outcome, msg = "fail", "the acceptance command failed" + ("" if code is None else f" (exit {code})")
        found.append({"id": sc["id"], "outcome": outcome, "message": msg, **({"untested": True} if untested else {})})
    ok = code == 0 and not problem and all(f["outcome"] == "pass" for f in found)
    try:
        Path(data_dir).mkdir(parents=True, exist_ok=True)  # the operator's folder, the root of the evidence writes
        kept = "earlier" if spec.get("earlier") else "evidence"
        _ingest(data_dir, pid, item, tmp, found, stamp, task_id, commit, kept)
    finally:  # a copy that fails leaves no evidence behind in the temp folder
        shutil.rmtree(tmp, ignore_errors=True)
    for f in found:
        prune(data_dir, (kept, pid, item, f["id"]))  # "evidence": as evidence_root
    # failing tests of no scenario; None when there is no result to tell them from
    stray = [c["name"] for c in cases if c["outcome"] == "fail" and not scenario_of(ids, c["name"])] if cases else None
    return {"ok": ok, "scenarios": found, "log_tail": text[-LOG_TAIL:], "exit_code": code, "stray": stray}


def _run_group(cmd: list[str], cwd, env: dict, timeout: int, **bind) -> tuple[int | None, str]:
    """Run the acceptance command through the project-command runner (`env` is the site's own variables, `bind` the
    runner's data_dir, ro, rw and the project repo). At a limit the whole process group is killed and the code is
    None, with the reason first in the text."""
    r = sandbox.run_project_command(cmd, kind="acceptance", cwd=cwd, timeout=timeout, env=env, **bind)
    return r.returncode, (f"{r.reason}\n{r.output}" if r.limit else r.output)


def _kind(name: str) -> str | None:
    low = name.lower()
    if low.endswith(".zip") and "trace" in low:
        return "trace"
    return next((k for k, ext in KINDS.items() if low.endswith(ext)), None)


def _evidence_files(out_dir: Path) -> list[Path]:
    """The evidence files of a run: regular files of a known kind under `out_dir`, found without following a link
    (the dir itself, a dir inside it and a file may all have been replaced by a symlink by the command)."""
    if out_dir.is_symlink() or not out_dir.is_dir():
        return []
    found = []
    for base, dirs, names in os.walk(out_dir, followlinks=False):
        dirs[:] = [d for d in dirs if not (Path(base) / d).is_symlink()]
        found += [Path(base) / n for n in names if _kind(n) and not (Path(base) / n).is_symlink()
                  and (Path(base) / n).is_file()]
    return found


def _utf8(name: str) -> str:
    """`name` with a `?` for each byte that is not UTF-8 (never longer), so that a link can hold it."""
    return name.encode("utf-8", "replace").decode()


def _fit(stem: str, end: str) -> str:
    """`stem` + `end`, with the stem cut so that the file name has at most 255 bytes."""
    return stem.encode()[:255 - len(end.encode())].decode("utf-8", "ignore") + end


def _copy_regular(src: Path, data_dir: Path | str, parts: tuple[str, ...], name: str) -> None:
    """Copy a regular file: opened with O_NOFOLLOW and checked after the open (a link or FIFO planted between the
    walk and here is refused), at most MAX_EVIDENCE_BYTES. It is read and written a chunk at a time to a temp name,
    then renamed, with no link below `data_dir` followed."""
    with open_safe(src, max_bytes=MAX_EVIDENCE_BYTES) as r:
        write_bytes_under(data_dir, parts, name, r)


def _ingest(data_dir: Path | str, pid: str, item: str, tmp: Path, found: list[dict], stamp: str, task_id: str,
            commit: str | None, kept: str) -> None:
    files = _evidence_files(tmp / "out")
    ids = [f["id"] for f in found]
    for f in found:
        parts = (kept, pid, item, f["id"], stamp)  # "evidence": as evidence_root
        dest = Path(data_dir).joinpath(*parts)
        for p in files:
            if scenario_of(ids, str(p.relative_to(tmp / "out")), path=True) != f["id"]:
                continue
            vp = viewport_of(f"{p.parent.name}/{p.name}")  # file name and its folder only
            name, n = (f"{vp}--{p.name}" if vp and not p.name.startswith(f"{vp}--") else p.name), 1
            name = _fit(_utf8(name).removesuffix(p.suffix), p.suffix)
            while (dest / name).exists():
                n += 1
                name = _fit(Path(name).stem, f"-{n}{p.suffix}")
            _copy_regular(p, data_dir, parts, name)
        write_bytes_under(data_dir, parts, "result.json", json.dumps({
            "outcome": f["outcome"], "message": f["message"], "task_id": task_id, "commit": commit,
            "ran_at": db.now(), "run": stamp}).encode())


def prune(root: Path | str, parts: tuple[str, ...], now: float | None = None) -> None:
    """In the scenario folder `root/parts...`: keep the newest run and the KEEP_FAILED newest failing runs; delete the
    rest. A run folder without a result younger than YOUNG_S is a run in progress and stays. Nothing is removed behind
    a link below `root`."""
    scenario_dir = Path(root).joinpath(*parts)
    now = time.time() if now is None else now
    done = []
    for p in sorted((x for x in scenario_dir.iterdir() if x.is_dir()), key=lambda x: x.name) if scenario_dir.is_dir() else []:
        try:
            outcome = json.loads(read_text_safe(p / "result.json")).get("outcome")
        except (OSError, ValueError):
            if now - p.stat().st_mtime < YOUNG_S:
                continue
            outcome = None
        done.append((p, outcome))
    keep = {done[-1][0]} if done else set()
    failing = [p for p, o in done[:-1] if o == "fail"]
    keep |= set(failing[-KEEP_FAILED:])
    for p, _ in done:
        if p not in keep:
            try:
                rmtree_under(root, parts, p.name)
            except ReadError as e:  # old runs that stay are no reason to fail the check
                log.warning("old acceptance runs were not removed: %s", e)


# views ------------------------------------------------------------------------------------------

def _runs(root: Path, scenario: str) -> list[dict]:
    d = root / scenario
    out = []
    for p in sorted((x for x in d.iterdir() if x.is_dir()), key=lambda x: x.name) if d.is_dir() else []:
        try:
            r = json.loads(read_text_safe(p / "result.json"))
        except (OSError, ValueError):
            continue
        r["run"] = p.name
        r["files"] = sorted(f.name for f in p.iterdir() if f.is_file() and f.name != "result.json"
                            and f.name == _utf8(f.name))  # an older run may hold a name that no link can carry
        out.append(r)
    return out


def scenario_view(data_dir, pid: str, item: str, scenario: dict, task_id: str | None = None) -> dict:
    runs = _runs(evidence_root(data_dir, pid, item), scenario["id"])
    if task_id:
        runs = [r for r in runs if r.get("task_id") == task_id]
    last = runs[-1] if runs else None
    ev: dict[str, list[str]] = {"screenshot": [], "video": [], "trace": []}
    by_vp: dict[str, dict[str, list[str]]] = {}
    if last:
        for f in last["files"]:
            k = _kind(f)
            if k:
                url = f"/v1/projects/{pid}/evidence/{item}/{scenario['id']}/{last['run']}/{quote(f, safe='')}"
                ev[k].append(url)
                vp = f.split("--", 1)[0] if "--" in f else None
                group = vp if vp in VIEWPORT_SIZES else "other"
                by_vp.setdefault(group, {"screenshot": [], "video": [], "trace": []})[k].append(url)
        if set(by_vp) == {"other"}:  # no file names a viewport: nothing to group
            by_vp = {}
    return {**scenario, "status": last["outcome"] if last else "not-run", "run": last["run"] if last else None,
            "ran_at": last["ran_at"] if last else None, "message": last["message"] if last else "",
            "task_id": last["task_id"] if last else None, "evidence": ev, "by_viewport": by_vp}


def latest_row(conn, pid: str, item: str):
    """The newest audit row of the scenarios of an item."""
    return conn.execute("SELECT action, detail FROM audit_event WHERE project_id = ? AND object_type = 'scenarios'"
                        " AND object_id = ? ORDER BY id DESC LIMIT 1", (pid, item)).fetchone()


def given_up(conn, pid: str, item: str) -> tuple[int, str] | None:
    """(tries, last error) when moshpit stopped starting the po-agent on this item, else None."""
    row = latest_row(conn, pid, item)
    d = json.loads(row["detail"] or "{}") if row else {}
    if row and row["action"] == PO_GAVE_UP:
        return d["restarts"], "it saved no scenarios"
    return (d.get("tries", 3), d.get("why") or d["code"]) if d.get("gave_up") else None


def _not_written_why(conn, pid: str, item: str) -> str | None:
    """Why nothing restarts the po-agent of an item in writing: a person's stop, a start given up, or the restart
    limit. Each says the way back."""
    row = latest_row(conn, pid, item)
    d = json.loads(row["detail"] or "{}") if row else {}
    why = None
    if row and row["action"] == PO_WAITS:
        held = stops.blocked(conn, pid, task_id=None, agent_id=d["agent"], lead=False, person=False, handoff=True)
        why = f"The PO agent waits until a person starts it. {held[1]}." if held else None
    elif row and row["action"] == PO_GAVE_UP:
        why = f"The PO agent was restarted {d['restarts']} times and saved no scenarios."
    elif d.get("gave_up"):
        why = f"The PO agent could not be started ({d['code']})."
        if d.get("why"):
            why += f" After {d['tries']} tries, last error: {d['why'].rstrip('.')[:160]}."
    return f"{why} Press Try again." if why else None


def _last_error(conn, pid: str, item: str) -> str | None:
    """What went wrong in the newest po-agent run for the item, short and without home paths. Once a second item has
    scenarios, only a run that named this one counts."""
    shared = conn.execute("SELECT COUNT(*) FROM scenario_set WHERE project_id = ?", (pid,)).fetchone()[0] > 1
    for run in conn.execute("SELECT r.id FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
                            " WHERE r.project_id = ? AND a.role_id = 'po-agent' ORDER BY r.rowid DESC", (pid,)).fetchall():
        events = [(r["kind"], json.loads(r["payload"])) for r in conn.execute(
            "SELECT kind, payload FROM run_event WHERE project_id = ? AND run_id = ? AND kind IN"
            " ('tool_call','tool_result','error') ORDER BY seq", (pid, run["id"]))]
        if shared and not any(k == "tool_call" and (p.get("input") or {}).get("item_id") == item for k, p in events):
            continue
        said = [p.get("message") if k == "error" else p.get("summary") for k, p in events
                if k == "error" or k == "tool_result" and p.get("ok") is False]
        said = [x for x in said if x]
        if not said:
            return None
        text = re.sub(r"\b[a-zA-Z][\w+.-]*://\S+", "<url>", scrub_paths(str(said[-1])))  # as a stuck cause is cleaned
        return " ".join(re.sub(r"(?<![\w>.~-])/[\w.-]+(?:/[\w.-]+)+", "<path>", text).split())[:200].rstrip(".")
    return None


def person_needed(conn, project: dict) -> dict | None:
    """An item whose builder tasks cannot merge before a person acts, for the home card: title, detail, the item to try
    again (`retry_item`), the test task to review again (`retry_task`), the item to waive (`waive_item`) and
    `merge_waits` (a task of it is in review). Such an item comes before the others."""
    if not settings(project)["on"]:
        return None
    pid, found = project["id"], None
    for s in conn.execute("SELECT item_id, status, test_task_id, exempt FROM scenario_set WHERE project_id = ? AND"
                          " status IN ('writing','approved') ORDER BY item_id", (pid,)).fetchall():
        item, exempt = s["item_id"], json.loads(s["exempt"] or "[]")
        open_ = [t for t in conn.execute(OPEN_BUILDER, (pid, item)).fetchall() if t["id"] not in exempt]
        waits = any(t["status"] == "review" for t in open_)
        tid = s["test_task_id"]
        back = s["status"] == "approved" and tid and retry.stuck_cause(conn, pid, tid, retry.PERSON_VIA)
        if back:  # its own merge waits too, also when no code task is open
            return {"title": f"The acceptance tests of {item} need you", "detail": back, "retry_task": tid,
                    "waive_item": item, "merge_waits": True}
        if not open_ or (found and not waits):
            continue
        ids = [t["id"] for t in open_]
        tasks = ", ".join(ids[:3]) + (f" and {len(ids) - 3} more" if len(ids) > 3 else "")
        if s["status"] == "writing" and (why := _not_written_why(conn, pid, item)):
            row = latest_row(conn, pid, item)
            gave_up = row["action"] != PO_WAITS
            ran = gave_up and row["action"] == PO_GAVE_UP  # a refused start made no run: the code says why
            last = _last_error(conn, pid, item) if ran else None
            found = {"title": f"The PO agent {'gave up on' if gave_up else 'waits for you on'} {tasks}",
                     "detail": f"{why.removesuffix(' Press Try again.')} {f'Last error: {last}. ' if last else ''}"
                               f"{tasks} cannot merge before the scenarios of {item} are written.", "retry_item": item}
        elif s["status"] == "approved" and conn.execute("SELECT 1 FROM task WHERE project_id = ? AND id = ? AND"
                                                        " status = 'cancelled'", (pid, s["test_task_id"])).fetchone():
            found = {"title": f"The acceptance tests of {item} were cancelled",
                     "detail": f"{tasks} cannot merge without them. Waive the acceptance of {item} with a note, or ask "
                               "the lead for new tests."}
        else:
            continue
        found |= {"waive_item": item, "merge_waits": waits}
        if waits:
            break
    return found


def item_view(conn, data_dir, pid: str, item: str, task_id: str | None = None) -> dict:
    s = get_set(conn, pid, item)
    if not s:
        return {"merge_waits": False, "warning": None, "item_id": item, "status": "none", "path": None, "uncovered": [], "no_criteria": False,
                "note": None, "test_task_id": None, "test_task_status": None, "scenarios": [], "totals": _totals([])}
    ts = None
    if s["test_task_id"]:
        row = conn.execute("SELECT status FROM task WHERE project_id = ? AND id = ?", (pid, s["test_task_id"])).fetchone()
        ts = row["status"] if row else None
    views = [scenario_view(data_dir, pid, item, sc, task_id) for sc in s["scenarios"]]
    built = any(t["status"] == "review" and t["id"] not in s["exempt"] for t in conn.execute(OPEN_BUILDER, (pid, item)))
    merge_waits = built and (s["status"] in ("writing", "review")
                             or s["status"] == "approved" and any(v["status"] != "pass" for v in views))
    warning = _not_written_why(conn, pid, item) if s["status"] == "writing" else None
    if s["status"] == "approved" and s["test_task_id"] and views and all(v["status"] == "not-run" for v in views) and \
            not conn.execute(OPEN_BUILDER, (pid, item)).fetchone() and ts == "done" and \
            conn.execute("SELECT 1 FROM task WHERE project_id = ? AND item_id = ? AND status = 'done' AND"
                         " COALESCE(role_id, 'backend-dev') NOT IN ('po-agent','test-agent')", (pid, item)).fetchone():
        warning = (f"The acceptance tests of {item} never ran: the builder tasks ended before they could. "
                   f"Waive the acceptance of {item} or add a task for the item.")
    return {"merge_waits": merge_waits, "warning": warning, "item_id": item, "status": s["status"], "path": s["path"], "uncovered": s["uncovered"],
            "no_criteria": s["no_criteria"], "note": s["note"], "approval_id": s["approval_id"],
            "test_task_id": s["test_task_id"], "test_task_status": ts, "scenarios": views, "totals": _totals(views)}


def _totals(views: list[dict]) -> dict:
    return {"pass": sum(v["status"] == "pass" for v in views), "fail": sum(v["status"] == "fail" for v in views),
            "not_run": sum(v["status"] == "not-run" for v in views)}


def done_summary(conn, pid: str, tid: str) -> str | None:
    """The builder's summary from its last moshpit_done (kept in the audit note of the move to review, 200 characters)."""
    for r in conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND object_type = 'task' AND object_id = ?"
                          " AND action = 'changed task status' ORDER BY id DESC", (pid, tid)):
        d = json.loads(r["detail"] or "{}")
        if d.get("to") == "review" and d.get("note"):
            return d["note"]
    return None


def evidence_file(data_dir, pid: str, item: str, scenario: str, run: str, name: str) -> tuple[BinaryIO, int, str]:
    """One evidence file, open, with its size and media type. The caller closes it. A project command made the file, so
    no link below the data folder is followed. The size limit is the one of the storage: what is stored can be opened."""
    media = next((m for ext, m in MEDIA_TYPES.items() if name.lower().endswith(ext)), None)
    try:
        if media and all(SEG_RE.fullmatch(x) for x in (item, scenario, run)):
            f, size = open_under(data_dir, ("evidence", pid, item, scenario, run), name, max_bytes=MAX_EVIDENCE_BYTES)
            return f, size, media
    except ReadError:  # missing, a link, a FIFO, a folder, too large: one answer for all
        pass
    raise GateError(404, "EVIDENCE_NOT_FOUND", "no such evidence file")
