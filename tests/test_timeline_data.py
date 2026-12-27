"""What the roadmap view sends for a timeline: criteria with their scenarios, tasks with covers and waits, loops."""

import json
from pathlib import Path

import pytest

PLAN = {"milestones": [{"id": "M0", "name": "Core", "items": [
    {"id": "R-1", "title": "Booking", "spec": "1. A slot is booked from\n   the calendar.\n2. A booking is cancelled.",
     "criteria_names": {"1": "Book a slot"},
     "tasks": [{"title": "Store", "owns": ["store.py"], "covers": "1"},
               {"title": "Routes", "owns": ["store.py", "routes.py"], "covers": "2"},
               {"title": "Polish", "owns": ["store.py", "routes.py"]}]},
    {"id": "R-2", "title": "Report", "after": ["R-1"], "spec": "1. A report is shown.",
     "tasks": [{"title": "Report", "owns": ["report.py"]}]},
    {"id": "R-3", "title": "Docs", "spec": "1. A page exists.", "tasks": [{"title": "Page", "owns": ["page.md"]}]}]}]}


@pytest.fixture
def planned(build_api):
    client, f = build_api()
    with client:
        f.plan_and_approve_specs(PLAN)
        yield f


def view(f):
    r = f.get("/roadmap/view")
    assert r.status_code == 200, r.text
    return r.json()


def items(f):
    return {i["id"]: i for p in view(f)["phases"] for i in p["items"]}


def sql(f, statement, *args):
    with f.c.app.state.flow.conn() as c:
        c.execute(statement, args)
        c.commit()


def test_criteria_come_with_their_name_and_full_text(planned):
    none = {"pass": 0, "fail": 0, "not_run": 0}
    assert items(planned)["R-1"]["criteria"] == [
        {"n": 1, "name": "Book a slot", "text": "A slot is booked from the calendar.", "scenarios": none},
        {"n": 2, "name": None, "text": "A booking is cancelled.", "scenarios": none}]


def test_tasks_come_with_covers_and_only_direct_waits(planned):
    tasks = {t["title"]: t for t in items(planned)["R-1"]["tasks"]}
    assert [tasks[n]["covers"] for n in ("Store", "Routes", "Polish")] == [[1], [2], []]
    assert tasks["Store"]["waits_for"] == []
    assert tasks["Routes"]["waits_for"] == [tasks["Store"]["id"]]
    assert tasks["Polish"]["waits_for"] == [tasks["Routes"]["id"]]  # not Store: Routes already waits for it
    assert {t["status"] for t in tasks.values()} == {"ready"}


def test_scenarios_are_counted_per_criterion(planned):
    scenarios = [{"id": "S1", "title": "a", "covers": [1]}, {"id": "S2", "title": "b", "covers": [1, 2]},
                 {"id": "S3", "title": "c", "covers": [2]}]
    sql(planned, "INSERT OR REPLACE INTO scenario_set (project_id, item_id, status, scenarios, updated_at)"
                 " VALUES ('demo', 'R-1', 'approved', ?, 't')", json.dumps(scenarios))
    root = Path(planned.c.app.state.runs.data_dir) / "evidence" / "demo" / "R-1"
    for sid, outcome in (("S1", "pass"), ("S2", "fail")):
        (root / sid / "run-1").mkdir(parents=True)
        (root / sid / "run-1" / "result.json").write_text(json.dumps(
            {"outcome": outcome, "ran_at": "t", "message": "", "task_id": "T-1"}))
    got = {c["n"]: c["scenarios"] for c in items(planned)["R-1"]["criteria"]}
    assert got == {1: {"pass": 1, "fail": 1, "not_run": 0}, 2: {"pass": 0, "fail": 1, "not_run": 1}}


def test_items_held_by_a_loop_say_so(planned):
    assert [i["in_loop"] for i in items(planned).values()] == [False, False, False]
    sql(planned, "UPDATE roadmap_item SET after_items = '[\"R-2\"]' WHERE id = 'R-1'")  # planned before loops were refused
    assert {k: i["in_loop"] for k, i in items(planned).items()} == {"R-1": True, "R-2": True, "R-3": False}


def test_a_loop_whose_items_are_done_blocks_nothing(planned):
    sql(planned, "UPDATE roadmap_item SET after_items = '[\"R-2\"]' WHERE id = 'R-1'")
    sql(planned, "UPDATE task SET status = 'done' WHERE item_id IN ('R-1', 'R-2')")
    assert [items(planned)[i]["in_loop"] for i in ("R-1", "R-2")] == [False, False]


def test_a_blocking_question_names_its_task(planned):
    tid = items(planned)["R-3"]["tasks"][0]["id"]
    sql(planned, "INSERT INTO approval (project_id, id, uid, gate, title, task_id, payload, configured_mode, mode,"
                 " created_at) VALUES ('demo', 'AP-90', 'u90', 'question', 'Q', ?, '{\"blocking\": true}', 'human',"
                 " 'human', 't')", tid)
    assert [b["task"] for b in items(planned)["R-3"]["blocked_by"] if b["kind"] == "question"] == [tid]


@pytest.mark.parametrize("text,on", [("acceptance: true\n", True), ("acceptance: false\n", False)], ids=["on", "off"])
def test_the_view_says_whether_acceptance_runs(planned, text, on):
    (planned.repo / ".moshpit/project.yaml").write_text(text)
    assert view(planned)["acceptance_on"] is on


def test_a_task_comes_with_when_its_work_started_and_ended(planned):
    tid = items(planned)["R-3"]["tasks"][0]["id"]
    assert items(planned)["R-3"]["tasks"][0]["started_at"] is None
    for ts, to in (("2026-01-01T10:00:00Z", "building"), ("2026-01-01T11:00:00Z", "done"),
                   ("2026-01-02T10:00:00Z", "building"), ("2026-01-02T12:00:00Z", "done")):  # reopened once
        moved(planned, tid, ts, to)
    sql(planned, "UPDATE task SET status = 'done' WHERE id = ?", tid)
    t = items(planned)["R-3"]["tasks"][0]
    assert (t["started_at"], t["ended_at"]) == ("2026-01-01T10:00:00Z", "2026-01-02T12:00:00Z")


def test_a_reopened_task_that_is_not_done_has_no_end(planned):
    tid = items(planned)["R-3"]["tasks"][0]["id"]
    moved(planned, tid, "2026-01-01T10:00:00Z", "building")
    moved(planned, tid, "2026-01-01T11:00:00Z", "done")
    sql(planned, "UPDATE task SET status = 'building' WHERE id = ?", tid)
    t = items(planned)["R-3"]["tasks"][0]
    assert (t["started_at"], t["ended_at"]) == ("2026-01-01T10:00:00Z", None)


def moved(f, tid, ts, to):
    sql(f, "INSERT INTO audit_event (uid, project_id, ts, actor_type, actor_id, action, object_type, object_id,"
           " detail, created_at) VALUES (?, 'demo', ?, 'moshpit', 'm', 'changed task status', 'task', ?, ?, ?)",
        f"{tid}{ts}", ts, tid, json.dumps({"to": to}), ts)
