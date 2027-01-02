"""A future milestone is a name, a goal and rough features that a person keeps for later. It has no items and no tasks,
and no plan adds any until a scope names it."""

import contextlib
from pathlib import Path

import pytest
import yaml

from moshpit import db
from moshpit.events import EventBus
from moshpit.flow import future, plan, roadmap_view
from moshpit.flow.plan_scope import Scope
from moshpit.gates.errors import GateError
from tests.test_flow import build_flow, plan_db  # noqa: F401  (fixtures)
from tests.test_plan_scope import BASE, item, only, roadmap, write

EXPORT = {"name": "Export", "goal": "A person takes their data out.", "features": ["CSV file", "Monthly report"]}


@pytest.fixture
def planned(plan_db):  # noqa: F811
    write(plan_db, BASE)
    return plan_db


def add(world, **fields):
    conn, project = world
    try:
        return future.add(conn, EventBus(), project, future.Future(**{**EXPORT, **fields}), actor_id="po")
    finally:
        conn.rollback()


def change(world, call, mid, **fields):
    conn, project = world
    try:
        if "after" in fields:
            return call(conn, EventBus(), project, mid, **fields, actor_id="po")
        body = [future.Future(**fields)] if fields else []
        return call(conn, EventBus(), project, mid, *body, actor_id="po")
    finally:
        conn.rollback()


def refused(call, code):
    with pytest.raises(GateError) as e:
        call()
    assert e.value.code == code, e.value.message


def milestones(world):
    conn, project = world
    return {m["id"]: m for m in plan.get_roadmap(conn, project["id"])["milestones"]}


def file_of(world):
    doc = yaml.safe_load(Path(world[1]["repo_path"], ".moshpit/roadmap.yaml").read_text())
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


def test_a_second_keep_under_the_same_name_keeps_it_once(planned):
    """A double tick or a second tab: a keep under a name already kept for later returns the one row, not a second."""
    first = add(planned)["id"]
    assert add(planned)["id"] == first
    assert [m for m in milestones(planned) if milestones(planned)[m]["name"] == "Export"] == [first]


def test_a_keep_of_the_same_name_as_an_empty_planned_milestone_is_its_own_row(planned):
    """The planner's empty milestone has no goal: it is no keep for later, so a keep under its name is a new row."""
    write(planned, {"milestones": [*BASE["milestones"], {"id": "M7", "name": "Export", "items": []}]})
    assert add(planned)["id"] != "M7"


def test_a_keep_of_the_same_name_as_a_filled_milestone_is_its_own_row(planned):
    """M3 is on the roadmap with its items now: it is planned work, so a keep under its name is a new row."""
    add(planned)  # M3 Export, kept for later
    write(planned, {"milestones": [{"id": "M3", "name": "Export", "items": [item("R-9")]}]},
          Scope(new_in=frozenset({"M3"})))
    assert add(planned)["id"] != "M3"


def test_a_keep_of_the_same_name_as_a_milestone_with_an_open_round_is_its_own_row(planned):
    """M3 has an open round: it is work under way, so a keep under its name is a new row."""
    add(planned)  # M3 Export, kept for later
    conn, project = planned
    conn.execute("INSERT INTO milestone_round (project_id, number, milestone_id, status, seen, created_at, updated_at)"
                 " VALUES (?, 1, 'M3', 'questions', '{}', '2026-12-30T00:00:00+00:00', '2026-12-30T00:00:00+00:00')",
                 (project["id"],))
    conn.commit()
    assert add(planned)["id"] != "M3"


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


def test_a_filled_milestone_is_planned_work_like_any_other(planned, tmp_path):
    add(planned)
    export = {"id": "M3", "name": "Export", "items": [item("R-9")]}
    write(planned, {"milestones": [export]}, Scope(new_in=frozenset({"M3"})))
    changed = {**export, "items": [{**item("R-9"), "title": "Export as CSV"}]}
    write(planned, {"milestones": [*BASE["milestones"], changed]})
    assert milestones(planned)["M3"]["items"][0]["title"] == "Export as CSV"
    conn, project = planned
    shown = {p["id"]: p for p in roadmap_view.build(conn, tmp_path, project["id"])["phases"]}
    assert shown["M3"]["future"] is False and shown["M1"]["lane"] == "now"
    assert shown["M3"]["lane"] == "later" and shown["M2"]["lane"] == "next"
    change(planned, plan_hold, "M3", after=["R-1"])


def plan_hold(conn, bus, project, mid, *, after, actor_id):
    return plan.set_after(conn, project, "milestone", mid, after, actor_id=actor_id)


@pytest.mark.parametrize("call, fields", [(future.edit, EXPORT), (future.remove, {})], ids=["edit", "remove"])
def test_an_empty_milestone_of_the_planner_is_not_one_a_person_kept(planned, call, fields):
    write(planned, {"milestones": [*BASE["milestones"], {"id": "M7", "name": "Sketch", "items": []}]})
    refused(lambda: change(planned, call, "M7", **fields), "MILESTONE_STARTED")
    assert "M7" in milestones(planned)


def test_a_milestone_kept_for_later_waits_for_nothing_yet(planned):
    mid = add(planned)["id"]
    refused(lambda: change(planned, plan_hold, mid, after=["R-2"]), "MILESTONE_KEPT")
    assert milestones(planned)[mid]["after"] == []
    change(planned, plan_hold, mid, after=[])


def test_the_planners_empty_milestone_can_still_be_held(planned):
    write(planned, {"milestones": [*BASE["milestones"], {"id": "M7", "name": "Sketch", "items": []}]})
    change(planned, plan_hold, "M7", after=["R-1"])
    assert milestones(planned)["M7"]["after"] == ["R-1"]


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


def test_an_older_database_gets_the_columns(tmp_path):
    path = tmp_path / "old.db"
    db.init_db(path)
    with contextlib.closing(db.connect(path)) as c:
        c.execute("ALTER TABLE milestone DROP COLUMN goal")
        c.execute("ALTER TABLE milestone DROP COLUMN features")
        c.execute("UPDATE schema_version SET version = 41")
        c.commit()
    db.init_db(path)
    with contextlib.closing(db.connect(path)) as c:
        assert {"goal", "features"} <= {r["name"] for r in c.execute("PRAGMA table_info(milestone)")}
