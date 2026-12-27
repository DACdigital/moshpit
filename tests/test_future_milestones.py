"""A future milestone is a name, a goal and rough features that a person keeps for later. It has no items and no tasks,
and no plan adds any until a scope names it."""

from pathlib import Path

import pytest
import yaml

from moshpit.events import EventBus
from moshpit.flow import future, plan
from moshpit.flow.plan_scope import Scope
from moshpit.gates.errors import GateError
from tests.test_flow import build_flow, plan_db  # noqa: F401  (fixtures)
from tests.test_plan_scope import BASE, item, only, roadmap, write

EXPORT = {"name": "Export", "goal": "A person takes their data out.", "features": ["CSV file", "Monthly report"]}


@pytest.fixture
def planned(plan_db):  # noqa: F811
    write(plan_db, BASE)
    return plan_db


def add(db, **fields):
    conn, project = db
    try:
        return future.add(conn, EventBus(), project, **{**EXPORT, **fields}, actor_id="po")
    finally:
        conn.rollback()


def change(db, call, mid, **fields):
    conn, project = db
    try:
        return call(conn, EventBus(), project, mid, **fields, actor_id="po")
    finally:
        conn.rollback()


def refused(call, code):
    with pytest.raises(GateError) as e:
        call()
    assert e.value.code == code, e.value.message


def milestones(db):
    conn, project = db
    return {m["id"]: m for m in plan.get_roadmap(conn, project["id"])["milestones"]}


def file_of(db):
    doc = yaml.safe_load(Path(db[1]["repo_path"], ".moshpit/roadmap.yaml").read_text())
    return {m["id"]: m for m in doc["milestones"]}


def test_a_person_keeps_a_milestone_for_later(planned):
    conn = planned[0]
    tasks_before = conn.execute("SELECT COUNT(*) FROM task").fetchone()[0]
    mid = add(planned, name="  Export ", features=[" CSV file ", "Monthly report"])["id"]
    assert mid == "M3"
    kept = milestones(planned)[mid]
    assert kept == {"id": "M3", "name": "Export", "goal": EXPORT["goal"], "features": EXPORT["features"], "after": [],
                    "status": "planned", "items": []}
    assert file_of(planned)[mid] == {"id": "M3", **EXPORT, "items": []}
    assert conn.execute("SELECT COUNT(*) FROM task").fetchone()[0] == tasks_before
    assert conn.execute("SELECT 1 FROM audit_event WHERE action = 'added future milestone' AND actor_type = 'human'"
                        ).fetchone()
    assert "goal" not in milestones(planned)["M1"]


@pytest.mark.parametrize("sql, code", [
    ("UPDATE project SET current_phase = 'design'", "WRONG_PHASE"),
    ("DELETE FROM roadmap_item", "NO_PLAN"),
], ids=["not in build", "no plan yet"])
def test_a_milestone_is_kept_for_later_only_beside_a_plan(planned, sql, code):
    planned[0].execute(sql)
    planned[0].commit()
    refused(lambda: add(planned), code)


def test_a_person_changes_and_removes_it_and_its_id_is_not_used_again(planned):
    mid = add(planned)["id"]
    change(planned, future.edit, mid, name="Reports", goal="New goal.", features=[])
    assert milestones(planned)[mid]["name"] == "Reports" and milestones(planned)[mid]["features"] == []
    assert file_of(planned)[mid]["goal"] == "New goal."
    change(planned, future.remove, mid)
    assert mid not in milestones(planned) and mid not in file_of(planned)
    assert add(planned)["id"] == "M4"


@pytest.mark.parametrize("call, fields", [(future.edit, EXPORT), (future.remove, {})], ids=["edit", "remove"])
def test_only_a_future_milestone_is_changed_or_removed_here(planned, call, fields):
    refused(lambda: change(planned, call, "M2", **fields), "MILESTONE_STARTED")
    refused(lambda: change(planned, call, "M9", **fields), "NOT_FOUND")


@pytest.mark.parametrize("sent", [False, True], ids=["left out", "sent as it is"])
def test_a_plan_keeps_a_future_milestone_after_the_planned_ones(planned, sent):
    add(planned)
    doc = roadmap(("M1", item("R-1")), ("M2", item("R-2"), item("R-3")), ("M4", item("R-4")))
    if sent:
        doc["milestones"].insert(0, {"id": "M3", "name": "Export", "items": []})
    write(planned, doc)
    got = milestones(planned)
    assert [*got] == ["M1", "M2", "M4", "M3"]
    assert got["M3"]["goal"] == EXPORT["goal"] and got["M3"]["features"] == EXPORT["features"]
    assert file_of(planned)["M3"]["goal"] == EXPORT["goal"]


@pytest.mark.parametrize("entry", [
    {"id": "M3", "name": "Export", "items": [item("R-9")]},
    {"id": "M3", "name": "Renamed", "items": []},
    {"id": "M3", "name": "Core", "items": [item("R-9")]},
], ids=["items added", "renamed", "id reused"])
def test_a_plan_without_a_scope_does_not_start_or_change_it(planned, entry):
    add(planned)
    before = milestones(planned)
    with pytest.raises(GateError) as e:
        write(planned, {"milestones": [*BASE["milestones"], entry]})
    assert e.value.code == "OUT_OF_SCOPE" and "M3 is kept for later" in e.value.message
    assert milestones(planned) == before


def test_a_scoped_plan_leaves_it_and_one_that_names_it_fills_it(planned):
    add(planned)
    write(planned, only(("M2", item("R-4"))), Scope(new_in=frozenset({"M2"})))
    assert milestones(planned)["M3"]["items"] == [] and milestones(planned)["M3"]["goal"] == EXPORT["goal"]
    write(planned, {"milestones": [{"id": "M3", "name": "Export", "items": [item("R-9")]}]},
          Scope(new_in=frozenset({"M3"})))
    got = milestones(planned)["M3"]
    assert [i["id"] for i in got["items"]] == ["R-9"] and got["goal"] == EXPORT["goal"]
    refused(lambda: change(planned, future.remove, "M3"), "MILESTONE_STARTED")


def test_a_failed_file_write_keeps_nothing(planned):
    repo = Path(planned[1]["repo_path"])
    (repo / ".moshpit/roadmap.yaml").write_text("milestones: [")
    refused(lambda: add(planned), "ROADMAP_FILE_UNREADABLE")
    assert "M3" not in milestones(planned)


BODY = {"name": "Export", "goal": "A goal.", "features": ["CSV"]}


def test_the_page_adds_changes_reorders_and_removes_it(build_flow):
    f = build_flow
    f.plan_and_approve_specs()
    made = f.ok(f.post("/roadmap/future", BODY), 201)
    mid = made["id"]
    f.ok(f.c.put(f.p + f"/roadmap/future/{mid}", json={**BODY, "name": "Reports"}))
    view = f.ok(f.get("/roadmap/view"))["phases"]
    assert [(p["id"], p["future"], p["lane"]) for p in view] == [("M1", False, "now"), (mid, True, "later")]
    assert view[1]["goal"] == "A goal." and view[1]["features"] == ["CSV"] and view[1]["name"] == "Reports"
    f.ok(f.c.put(f.p + "/roadmap/order", json={"kind": "milestone", "id": mid, "position": 1, "reason": "first"}))
    view = f.ok(f.get("/roadmap/view"))["phases"]
    assert [(p["id"], p["lane"]) for p in view] == [(mid, "later"), ("M1", "now")]
    f.ok(f.c.delete(f.p + f"/roadmap/future/{mid}"))
    assert [p["id"] for p in f.ok(f.get("/roadmap/view"))["phases"]] == ["M1"]


@pytest.mark.parametrize("bad", [
    {"name": "  "}, {"name": "x" * 81}, {"goal": " "}, {"goal": "x" * 501}, {"features": ["x"] * 11},
    {"features": [" "]}, {"features": ["x" * 201]},
], ids=["no name", "long name", "no goal", "long goal", "too many features", "blank feature", "long feature"])
def test_the_page_refuses_a_bad_form(build_flow, bad):
    f = build_flow
    f.plan_and_approve_specs()
    assert f.post("/roadmap/future", {**BODY, **bad}).status_code == 422
    assert len(f.ok(f.get("/roadmap"))["milestones"]) == 1
