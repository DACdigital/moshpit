"""An approved order replaced the only code task of an item and its work merged: the item's test task has nothing
left to wait for and is closed with it."""

import json

import pytest

from moshpit import audit, db, stops
from moshpit.flow import next_action, plan
from moshpit.gates import tasks
from tests.test_acceptance_earlier import two_items  # noqa: F401 - the fixture

SCENARIO = [{"id": "S1", "title": "Help", "covers": [], "given": "no number", "when": "help is asked", "then": "a line"}]


def add_change(c, cid, status, test_task=None):
    c.execute("INSERT INTO scenario_change (project_id, id, code_task, item_id, scenarios, reason, test_task, status,"
              " created_at) VALUES ('demo', ?, 'T-60', '', '[]', 'why', ?, ?, 'now')", (cid, test_task, status))


@pytest.fixture
def left(two_items):  # noqa: F811
    """T-60 carried the order SC-1 and merged; SC-1 replaced T-63, the only code task of R-8; T-64, its test task,
    is approved and in review."""
    f = two_items
    with f.c.app.state.flow.conn() as c:
        c.execute("INSERT INTO milestone (project_id, id, name, position) VALUES ('demo', 'M-9', 'Nine', 9)")
        c.execute("INSERT INTO roadmap_item (project_id, id, milestone_id, title, position, spec_path) VALUES"
                  " ('demo', 'R-8', 'M-9', 'Older checks', 1, 'docs/r8.md')")
        for tid, item, role, status in (("T-60", "R-1", "backend-dev", "done"), ("T-63", "R-8", "qa", "stuck"),
                                        ("T-64", "R-8", "test-agent", "review")):
            c.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, role_id, status, branch,"
                      " created_by, created_at) VALUES ('demo', ?, ?, ?, 'build', 'Old', ?, ?, ?, 'po', 'now')",
                      (tid, tid, item, role, status, f"task/{tid}"))
        f.git("branch", "task/T-64", "main")
        c.execute("INSERT INTO scenario_set (project_id, item_id, status, scenarios, test_task_id, updated_at)"
                  " VALUES ('demo', 'R-8', 'approved', ?, 'T-64', 'now')", (json.dumps(SCENARIO),))
        add_change(c, "SC-1", "merged")
        tasks.apply_transition(c, "demo", "T-63", "cancelled", actor_type="moshpit", actor_id="moshpit",
                               note="replaced by SC-1", via="scenario change")
        c.commit()
    return f


def check(f):
    f.c.portal.call(f.c.app.state.flow.stalled_pass)  # what a server start runs


def state(f):
    with f.c.app.state.flow.conn() as c:
        road = {i["id"]: i["status"] for m in plan.get_roadmap(c, "demo")["milestones"] for i in m["items"]}
        waiting = [t["id"] for t in next_action.stalled(c, "demo", 0, {"T-64"})]
        return f.task("T-64")["status"], plan.item_done(c, "demo", "R-8"), road["R-8"], "T-64" in waiting


def test_the_test_task_is_closed_with_the_replaced_code_task(left):
    assert state(left) == ("review", False, "building", True)
    check(left)
    assert state(left) == ("cancelled", True, "done", False)
    note = json.loads(left.sql("SELECT detail FROM audit_event WHERE object_id = 'T-64' ORDER BY id DESC LIMIT 1")
                      [0]["detail"])["note"]
    assert note == "closed with the replaced task T-63: its work merged with T-60"
    assert left.git("rev-parse", "--verify", "task/T-64")
    check(left)
    assert len(left.sql("SELECT 1 FROM audit_event WHERE object_id = 'R-8' AND action = ?", plan.FINISHED_WITH_REPLACED)) == 1


def test_the_look_after_a_merge_closes_it_too(left):
    left.c.portal.call(left.c.app.state.flow.release_holds, "demo")
    assert state(left)[0] == "cancelled"


def run(f, sql, *args):
    with f.c.app.state.flow.conn() as c:
        c.execute(sql, args)
        c.commit()


def by_a_person(f, monkeypatch):
    with f.c.app.state.flow.conn() as c:
        tasks.apply_transition(c, "demo", "T-64", "building", actor_type="human", actor_id="po", note="mine")
        c.commit()


def stopped(f, monkeypatch):
    monkeypatch.setattr(stops, "work_stopped_at", lambda c, pid, tid: "now" if tid == "T-64" else None)


def busy(f, monkeypatch):
    f.c.app.state.flow.checking[("demo", "T-64")] = "tests"


def replanned(f, monkeypatch):
    monkeypatch.setattr(f.c.app.state.flow, "replan_state", lambda c, pid: {"items": ["R-8"], "proposal": "P-1"})


def other_code(status):
    def add(f, monkeypatch):
        run(f, "INSERT INTO task (project_id, id, uid, item_id, phase_id, title, role_id, status, branch, created_by,"
               " created_at) VALUES ('demo','T-65','u65','R-8','build','More','backend-dev',?,'task/T-65','po','now')",
            status)
    return add


def not_merged(f, monkeypatch):
    run(f, "UPDATE scenario_change SET status = 'approved'")


def cancelled_otherwise(f, monkeypatch):
    with f.c.app.state.flow.conn() as c:  # a later line: somebody else cancelled it
        audit.record(c, "demo", "changed task status", "task", "T-63", {"to": "cancelled", "via": "api"},
                     actor_type="human", actor_id="po")
        c.commit()


def writes_for_another_order(f, monkeypatch):
    with f.c.app.state.flow.conn() as c:
        add_change(c, "SC-2", "approved", "T-64")
        c.commit()


@pytest.mark.parametrize("keeps", [by_a_person, stopped, busy, other_code("ready"), other_code("done"), not_merged,
                                   cancelled_otherwise, writes_for_another_order, replanned],
                         ids=["person", "stop", "busy", "open code", "merged code", "order not merged",
                              "not replaced", "writes tests", "replan"])
def test_the_test_task_stays(left, monkeypatch, keeps):
    keeps(left, monkeypatch)
    before = left.task("T-64")["status"]
    left.c.portal.call(left.c.app.state.flow.release_holds, "demo")
    assert left.task("T-64")["status"] == before


def test_work_added_later_and_dropped_does_not_count_the_item_done(left):
    check(left)
    run(left, "INSERT INTO task (project_id, id, uid, item_id, phase_id, title, role_id, status, branch, created_by,"
              " created_at) VALUES ('demo','T-65','u65','R-8','build','More','backend-dev','ready','task/T-65','po','now')")
    assert state(left)[1] is False
    run(left, "UPDATE task SET status = 'cancelled' WHERE id = 'T-65'")
    assert state(left)[1:3] == (False, "backlog")


def test_a_merged_test_task_stays(left):
    run(left, "UPDATE task SET status = 'done' WHERE id = 'T-64'")
    left.c.portal.call(left.c.app.state.flow.release_holds, "demo")
    assert left.task("T-64")["status"] == "done"


def test_a_paused_project_is_repaired_and_nothing_starts(left):
    run(left, "INSERT OR REPLACE INTO dispatch_state (project_id, paused_at) VALUES ('demo', 'now')")
    runs = len(left.sql("SELECT 1 FROM run"))
    check(left)
    assert left.task("T-64")["status"] == "cancelled"
    assert len(left.sql("SELECT 1 FROM run")) == runs


@pytest.mark.parametrize("two_items", [{"dispatch_auto": True}], indirect=True, ids=["auto"])
def test_a_later_item_that_waits_for_the_closed_one_starts_after_the_repair(left):
    run(left, "INSERT INTO roadmap_item (project_id, id, milestone_id, title, position, spec_path, after_items) VALUES"
              " ('demo', 'R-9', 'M-9', 'Next', 2, 'docs/r9.md', '[\"R-8\"]')")
    run(left, "INSERT INTO task (project_id, id, uid, item_id, phase_id, title, role_id, status, branch, created_by,"
              " created_at) VALUES ('demo','T-66','u66','R-9','build','Next','qa','ready','task/T-66','po','now')")
    run(left, "UPDATE project SET autonomy = 'autonomous'")
    with left.c.app.state.flow.conn() as c:
        assert plan.task_hold(c, "demo", tasks.get(c, "demo", "T-66")) == ["R-8"]
    check(left)
    with left.c.app.state.flow.conn() as c:
        assert plan.task_hold(c, "demo", tasks.get(c, "demo", "T-66")) == []
    left.until(lambda: left.task("T-66")["status"] != "ready", "T-66 starts")


@pytest.mark.parametrize("paused", [False, True], ids=["stop all", "stop all, paused"])
def test_a_stop_of_the_project_keeps_the_test_task(left, paused):
    run(left, "INSERT INTO start_stop (project_id, scope, stopped_at) VALUES ('demo', ?, ?)", stops.PROJECT, db.now())
    if paused:
        run(left, "INSERT OR REPLACE INTO dispatch_state (project_id, paused_at) VALUES ('demo', 'now')")
    check(left)
    assert left.task("T-64")["status"] == "review"
