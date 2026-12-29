"""The round of a milestone kept for later, first half: it starts, the analyst writes what changes, then the architect."""

import asyncio
import contextlib
import json
from pathlib import Path

import pytest

from moshpit import db
from moshpit.flow import discovery, future
from moshpit.gates.errors import GateError
from tests.test_flow import build_flow  # noqa: F401
from tests.test_plan_kept_now import PAGE
from tests.waiting import until

EXPORT = {"name": "Export", "goal": "A person takes their data out.", "features": ["CSV file"]}
CHANGE = {"delivers": "A CSV download.", "sections": {"scope": "Phase 2: CSV export."}, "screens_change": False,
          "data_access": False}
ARCH_CHANGE = {"sections": {"decisions": "ADR-02: write CSV with the standard library."}}


class Crew:
    """The scripted analyst and architect of a round. What each was told and what the tool answered."""

    def __init__(self, f):
        self.told: dict[str, list[str]] = {"analyst": [], "architect": []}
        self.tools: dict = {}
        for role in self.told:
            f.script.on[role] = self.agent(role)

    def agent(self, role):
        async def fn(client, text, tools):
            self.told[role].append(text)
            self.tools[role] = tools
        return fn


@pytest.fixture
def round_(build_flow):  # noqa: F811
    f = build_flow
    f.plan_and_approve_specs()
    f.mid = f.ok(f.post("/roadmap/future", EXPORT), 201)["id"]
    f.service = f.c.app.state.flow
    f.crew = Crew(f)
    return f


def start(f, mid=None):
    return f.c.portal.call(f.service.start_milestone, "demo", mid or f.mid)


def started(f, role="analyst"):
    until(lambda: f.crew.told[role], f"{role} told")
    return f.crew.tools[role]


def write(f, role, **change):
    return f.c.portal.call(lambda: f.crew.tools[role].change_write(**change))


def refused(call, code):
    with pytest.raises(GateError) as e:
        call()
    assert e.value.code == code, e.value.message
    return e.value.message


def rounds(f):
    return f.sql("SELECT * FROM milestone_round ORDER BY number")


def to_architect(f, **over):
    start(f)
    started(f)
    said = write(f, "analyst", **{**CHANGE, **over})
    started(f, "architect")
    return said


def documents(f):
    return {d: discovery.read_sections(f.repo, d) for d in discovery.DOCS}


def test_a_started_round_tells_the_analyst_what_to_ask_about(round_):
    f = round_
    start(f)
    started(f)
    told = f.crew.told["analyst"][0]
    assert told.startswith("New milestone")
    for part in (EXPORT["name"], EXPORT["goal"], "CSV file", "Phase 1: add(a, b) only.", "moshpit_ask_batch",
                 "moshpit_change_write"):
        assert part in told, part
    [row] = rounds(f)
    assert (row["milestone_id"], row["status"]) == (f.mid, "questions")


def test_both_write_their_changes_and_the_round_waits_for_a_signature(round_):
    f = round_
    before = documents(f)
    to_architect(f)
    assert CHANGE["delivers"] in f.crew.told["architect"][0]
    assert CHANGE["sections"]["scope"] in f.crew.told["architect"][0]
    write(f, "architect", **ARCH_CHANGE)
    [row] = rounds(f)
    assert row["status"] == "sign"
    assert (row["delivers"], row["screens"], row["data_access"]) == (CHANGE["delivers"], 0, 0)
    assert json.loads(row["brief_changes"]) == CHANGE["sections"]
    assert json.loads(row["architecture_changes"]) == ARCH_CHANGE["sections"]
    assert documents(f) == before  # nothing is written before the signature
    for role, change in (("analyst", CHANGE), ("architect", ARCH_CHANGE)):
        refused(lambda: write(f, role, **change), "NO_ROUND")


@pytest.mark.parametrize("given, stored", [(True, 1), (False, 0), (None, None)], ids=["yes", "no", "not said"])
def test_data_access_is_yes_no_or_not_known(round_, given, stored):
    to_architect(round_, data_access=given)
    assert rounds(round_)[0]["data_access"] == stored


BAD = [
    ("analyst", {"delivers": " "}, "BAD_CHANGE"),
    ("analyst", {"delivers": None}, "BAD_CHANGE"),
    ("analyst", {"delivers": "x" * 2001}, "BAD_CHANGE"),
    ("analyst", {"screens_change": None}, "BAD_CHANGE"),
    ("analyst", {"screens_change": "no"}, "BAD_CHANGE"),
    ("analyst", {"data_access": "no"}, "BAD_CHANGE"),
    ("analyst", {"sections": None}, "BAD_CHANGE"),
    ("analyst", {"sections": {"decisions": "x"}}, "UNKNOWN_SECTION"),
    ("analyst", {"sections": {"scope": " "}}, "BAD_SECTION_TEXT"),
    ("analyst", {"sections": {"scope": "a\n## Goal\nb"}}, "BAD_SECTION_TEXT"),
    ("architect", {"sections": {"scope": "x"}}, "UNKNOWN_SECTION"),
    ("architect", {"delivers": "x"}, "BAD_CHANGE"),
    ("architect", {"screens_change": False}, "BAD_CHANGE"),
    ("architect", {"data_access": False}, "BAD_CHANGE"),
]


@pytest.mark.parametrize("role, over, code", BAD, ids=[f"{r}-{next(iter(o))}-{i}" for i, (r, o, _) in enumerate(BAD)])
def test_a_bad_change_is_refused_and_not_kept(round_, role, over, code):
    f = round_
    start(f)
    started(f)
    if role == "architect":
        write(f, "analyst", **CHANGE)
        started(f, role)
    before = rounds(f)
    refused(lambda: write(f, role, **{**(CHANGE if role == "analyst" else ARCH_CHANGE), **over}), code)
    assert rounds(f) == before


def test_an_architect_may_say_that_nothing_changes(round_):
    to_architect(round_)
    write(round_, "architect", sections={})
    assert rounds(round_)[0]["status"] == "sign"


def test_a_section_changed_since_the_round_started_is_shown_again(round_):
    f = round_
    start(f)
    started(f)
    f.ok(f.c.put(f.p + "/discovery/sections/scope", json={"text": "Changed by a person."}))
    assert "Changed by a person." in refused(lambda: write(f, "analyst", **CHANGE), "TEXT_CHANGED")
    write(f, "analyst", **CHANGE)  # it has read the new text now
    assert json.loads(rounds(f)[0]["brief_changes"]) == CHANGE["sections"]


def test_no_change_is_written_while_the_analysts_questions_are_open(round_):
    f = round_
    start(f)
    tools = started(f)
    f.c.portal.call(tools.ask_batch, [{"question": "Which columns?", "why": "They make the file.",
                                       "suggested_answer": "All", "kind": "legal"}])
    refused(lambda: write(f, "analyst", **CHANGE), "QUESTIONS_OPEN")
    [q] = f.approvals("stuck")
    f.ok(f.decide(q["id"], "answer", answer="Only name and sum."))
    until(lambda: any("Only name and sum." in t for t in f.crew.told["analyst"]), "answer told")
    write(f, "analyst", **CHANGE)
    assert not f.sql("SELECT 1 FROM audit_event WHERE action = 'late answer due'")  # the analyst acts on it itself


def test_only_one_round_is_open(round_):
    f = round_
    other = f.ok(f.post("/roadmap/future", {**EXPORT, "name": "Print"}), 201)["id"]
    start(f)
    refused(lambda: start(f, other), "ROUND_OPEN")
    refused(lambda: start(f), "ROUND_OPEN")
    assert len(rounds(f)) == 1


def test_two_starts_at_once_open_one_round(round_):
    f = round_
    other = f.ok(f.post("/roadmap/future", {**EXPORT, "name": "Print"}), 201)["id"]

    async def both():
        return await asyncio.gather(f.service.start_milestone("demo", f.mid),
                                    f.service.start_milestone("demo", other), return_exceptions=True)

    results = f.c.portal.call(both)
    assert [r.code for r in results if isinstance(r, GateError)] == ["ROUND_OPEN"]
    assert len(rounds(f)) == 1


def test_the_milestone_of_a_round_is_not_changed_removed_or_planned(round_):
    f = round_
    start(f)
    for r in (f.c.put(f.p + f"/roadmap/future/{f.mid}", json={**EXPORT, "name": "Other"}),
              f.c.delete(f.p + f"/roadmap/future/{f.mid}"),
              f.post("/planning/start", {"milestone": f.mid}, headers=PAGE)):
        assert r.status_code == 409 and r.json()["error"]["code"] == "ROUND_OPEN", r.text


@pytest.mark.parametrize("sql, mid, code", [
    ("UPDATE project SET current_phase = 'design'", None, "WRONG_PHASE"),
    (None, "M1", "MILESTONE_STARTED"),
    (None, "M9", "NOT_FOUND"),
], ids=["not in build", "in the plan", "unknown"])
def test_only_a_kept_milestone_of_a_project_in_build_starts(round_, sql, mid, code):
    f = round_
    if sql:
        with contextlib.closing(db.connect(f.c.app.state.db_path)) as c:
            c.execute(sql)
            c.commit()
    refused(lambda: start(f, mid), code)
    assert rounds(f) == []


def test_a_start_that_cannot_start_the_analyst_leaves_no_round(round_):
    f = round_
    with contextlib.closing(db.connect(f.c.app.state.db_path)) as c:
        c.execute("UPDATE agent SET def_status = 'retired' WHERE role_id = 'analyst'")
        c.commit()
    refused(lambda: start(f), "NO_AGENT")
    assert rounds(f) == []


def test_a_dropped_round_takes_no_more_changes(round_):
    f = round_
    start(f)
    started(f)
    with contextlib.closing(db.connect(f.c.app.state.db_path)) as c:
        c.execute("UPDATE milestone_round SET status = 'dropped'")
        c.commit()
    refused(lambda: write(f, "analyst", **CHANGE), "NO_ROUND")


def test_an_older_database_gets_the_table(tmp_path):
    path = tmp_path / "old.db"
    db.init_db(path)
    with contextlib.closing(db.connect(path)) as c:
        c.execute("DROP TABLE milestone_round")
        c.execute("UPDATE schema_version SET version = 48")
        c.commit()
    db.init_db(path)
    with contextlib.closing(db.connect(path)) as c:
        assert c.execute("SELECT COUNT(*) FROM milestone_round").fetchone()[0] == 0


def test_only_the_runs_of_the_round_write(round_):
    f = round_
    start(f)
    started(f)
    with contextlib.closing(db.connect(f.c.app.state.db_path)) as c:  # the round belongs to another run
        c.execute("UPDATE milestone_round SET analyst_run = 'A-99.1'")
        c.commit()
    refused(lambda: write(f, "analyst", **CHANGE), "NO_ROUND")


def test_a_milestone_a_planner_was_told_to_plan_does_not_start(round_):
    f = round_

    async def planner(client, text, tools):
        f.crew.told.setdefault("planner", []).append(text)

    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start", {"milestone": f.mid}, headers=PAGE), 201)
    until(lambda: f.crew.told.get("planner"), "planner told")
    refused(lambda: start(f), "MILESTONE_BEING_PLANNED")
    assert rounds(f) == []


def test_an_architect_that_could_not_start_is_started_by_the_next_write(round_):
    f = round_
    start(f)
    started(f)
    with contextlib.closing(db.connect(f.c.app.state.db_path)) as c:
        c.execute("UPDATE agent SET def_status = 'retired' WHERE role_id = 'architect'")
        c.commit()
    assert "no active agent" in write(f, "analyst", **CHANGE)
    with contextlib.closing(db.connect(f.c.app.state.db_path)) as c:
        c.execute("UPDATE agent SET def_status = 'active' WHERE role_id = 'architect'")
        c.commit()
    write(f, "analyst", **CHANGE)
    started(f, "architect")


def test_the_home_folder_is_not_kept_in_a_change(round_):
    f = round_
    path = f"{Path.home()}/data.csv"
    to_architect(f, delivers=f"Reads {path}.", sections={"scope": f"Import {path}."})
    [row] = rounds(f)
    assert row["delivers"] == "Reads ~/data.csv."
    assert json.loads(row["brief_changes"]) == {"scope": "Import ~/data.csv."}


def test_another_role_cannot_write_a_change(round_):
    f = round_

    async def planner(client, text, tools):
        f.crew.tools["planner"] = tools

    f.script.on["planner"] = planner
    start(f)
    f.c.portal.call(f.service._start, "demo", "planner", "Hello.")
    started(f, "planner")
    with pytest.raises(PermissionError):
        write(f, "planner", **CHANGE)


def test_the_milestone_of_a_round_is_not_one_a_planner_may_fill(round_):
    f = round_
    conn = db.connect(f.c.app.state.db_path)
    with contextlib.closing(conn):
        assert [r["id"] for r in future.kept(conn, "demo", [f.mid])] == [f.mid]
        start(f)
        assert future.kept(conn, "demo", [f.mid]) == []


def test_a_changed_proposal_reaches_the_architect_at_work(round_):
    f = round_
    to_architect(f)
    write(f, "analyst", **{**CHANGE, "delivers": "A CSV and a PDF download."})
    until(lambda: any("A CSV and a PDF download." in t for t in f.crew.told["architect"]), "architect told")
    assert rounds(f)[0]["delivers"] == "A CSV and a PDF download."
