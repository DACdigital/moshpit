"""What the merge card is told about the checks of the merged code: the project's tests and, per item, how many
acceptance scenarios passed. An item whose tests did not run says so."""

import pytest

from moshpit.flow import acceptance
from tests.flow_env import builder
from tests.test_acceptance import to_scenario_gate
from tests.test_acceptance_earlier import KEEPS, merge_r1, two_items  # noqa: F401 - the fixture


def card_of(f, r):
    assert r.status_code == 201, r.text
    return r.json()["approval"]["payload"]


def test_the_card_counts_the_scenarios_of_the_own_and_each_earlier_item(two_items):  # noqa: F811
    f = two_items
    p = card_of(f, merge_r1(f, KEEPS))
    assert p["merged_with_main"] == "tests pass"
    assert p["acceptance"] == [{"item": "R-1", "passed": 2, "total": 2, "own": True},
                               {"item": "R-0", "passed": 1, "total": 1}]


def test_an_item_whose_tests_are_not_due_names_the_tasks_it_waits_for(two_items):  # noqa: F811
    f = two_items
    f.script.on["backend-dev"] = builder({"add.py": KEEPS})
    f.ok(f.decide(to_scenario_gate(f)["id"]))
    for tid in ("T-1", "T-2"):
        f.ok(f.post(f"/tasks/{tid}/assign"), 201)
        f.wait_task(tid, "review")
        f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], f"review of {tid}")
    with f.c.app.state.flow.conn() as c:  # one code task of R-1 is still to be built, one reached review
        c.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, role_id, status, branch, created_by,"
                  " created_at) VALUES ('demo', 'T-80', 'T-80', 'R-1', 'build', 'More', 'backend-dev', 'ready',"
                  " 'task/T-80', 'po', 'now')")
        c.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, role_id, status, branch, created_by,"
                  " created_at) VALUES ('demo', 'T-81', 'T-81', 'R-1', 'build', 'More', 'backend-dev', 'review',"
                  " 'task/T-81', 'po', 'now')")
        c.commit()
    p = card_of(f, f.post("/tasks/T-1/merge-request"))
    # T-80 is ready and T-81 is in review: both are open code tasks of R-1, so the card waits for both
    assert p["acceptance"] == [{"item": "R-0", "passed": 1, "total": 1},
                               {"item": "R-1", "passed": 0, "total": 2, "waiting": ["T-80", "T-81"]}]


def test_a_task_does_not_wait_for_itself(two_items):  # noqa: F811
    f = two_items
    f.script.on["backend-dev"] = builder({"add.py": KEEPS})
    f.ok(f.decide(to_scenario_gate(f)["id"]))
    for tid in ("T-1", "T-2"):
        f.ok(f.post(f"/tasks/{tid}/assign"), 201)
        f.wait_task(tid, "review")
        f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], f"review of {tid}")
    with f.c.app.state.flow.conn() as c:  # the other two merged: the task asked about is the only open code task of R-1
        c.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, role_id, status, branch, created_by,"
                  " created_at) VALUES ('demo', 'T-80', 'T-80', 'R-1', 'build', 'More', 'backend-dev', 'ready',"
                  " 'task/T-80', 'po', 'now')")
        c.execute("UPDATE task SET status = 'done' WHERE id IN ('T-1', 'T-2')")
        c.commit()
        project = dict(c.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
        line = acceptance.not_due_line(c, project, {"id": "T-80", "item_id": "R-1"}, [])
    assert line["waiting"] == []  # a task is never in its own waiting list


def test_a_review_task_is_named_so_the_card_waits_and_not_says_no_open_task(two_items):  # noqa: F811
    """The other code task of the item reached review during the check: it is still open, so the line waits for it.
    Before, the review filter left waiting empty and the card claimed no open task builds the item."""
    f = two_items
    f.script.on["backend-dev"] = builder({"add.py": KEEPS})
    f.ok(f.decide(to_scenario_gate(f)["id"]))
    for tid in ("T-1", "T-2"):
        f.ok(f.post(f"/tasks/{tid}/assign"), 201)
        f.wait_task(tid, "review")
        f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], f"review of {tid}")
    with f.c.app.state.flow.conn() as c:  # another builder task of R-1 reached review; T-1's own tests did not run
        c.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, role_id, status, branch, created_by,"
                  " created_at) VALUES ('demo', 'T-81', 'T-81', 'R-1', 'build', 'More', 'backend-dev', 'review',"
                  " 'task/T-81', 'po', 'now')")
        c.commit()
        project = dict(c.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
        line = acceptance.not_due_line(c, project, {"id": "T-1", "item_id": "R-1"}, [])
    assert line["waiting"] == ["T-81"]  # the builder task in review is open: named, so the card waits, not "no open task"


@pytest.mark.parametrize("change,item,ran,listed", [
    ("", "R-0", [], True),
    ("", "R-0", [{"item": "R-0"}], False),
    ("", None, [], False),
    ("", "R-9", [], False),
    ("status = 'waived'", "R-0", [], False),
    ("scenarios = '[]'", "R-0", [], False),
    ("test_task_id = NULL", "R-0", [], False),
], ids=["did not run", "ran", "a task of no item", "no set", "waived", "no scenarios", "no test task"])
def test_which_item_gets_a_line_that_its_tests_are_not_due(two_items, change, item, ran, listed):  # noqa: F811
    with two_items.c.app.state.flow.conn() as c:
        if change:
            c.execute(f"UPDATE scenario_set SET {change}")
        project = dict(c.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
        assert bool(acceptance.not_due_line(c, project, {"id": "T-1", "item_id": item}, ran)) is listed
        c.rollback()


def test_the_card_names_no_acceptance_when_nothing_ran(two_items):  # noqa: F811
    f = two_items
    y = f.repo / ".moshpit" / "project.yaml"
    y.write_text(y.read_text() + "acceptance: false\n")  # nothing runs, no scenario gate is opened
    f.script.on["backend-dev"] = builder({"add.py": KEEPS})
    f.plan_and_approve_specs()  # no test-agent task without acceptance
    f.ok(f.post("/tasks/T-1/assign"), 201)
    f.wait_task("T-1", "review")
    f.until(lambda: f.get("/tasks/T-1/checks").json()["reviews"], "review of T-1")
    p = card_of(f, f.post("/tasks/T-1/merge-request"))
    assert p["merged_with_main"] == "tests pass"
    assert "acceptance" not in p


def test_a_project_without_acceptance_tests_gets_no_line(two_items):  # noqa: F811
    f = two_items
    y = f.repo / ".moshpit" / "project.yaml"
    y.write_text(y.read_text() + "acceptance: false\n")
    with f.c.app.state.flow.conn() as c:
        project = dict(c.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
        assert acceptance.not_due_line(c, project, {"id": "T-1", "item_id": "R-0"}, []) is None
