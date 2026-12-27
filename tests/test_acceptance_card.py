"""What the merge card is told about the checks of the merged code: the project's tests and, per item, how many
acceptance scenarios passed. An item whose tests did not run says so."""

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


def test_an_item_whose_tests_were_not_due_shows_as_not_run(two_items):  # noqa: F811
    f = two_items
    f.script.on["backend-dev"] = builder({"add.py": KEEPS})
    f.ok(f.decide(to_scenario_gate(f)["id"]))
    for tid in ("T-1", "T-2"):
        f.ok(f.post(f"/tasks/{tid}/assign"), 201)
        f.wait_task(tid, "review")
        f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], f"review of {tid}")
    with f.c.app.state.flow.conn() as c:  # another code task of R-1 is still to be built
        c.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, role_id, status, branch, created_by,"
                  " created_at) VALUES ('demo', 'T-80', 'T-80', 'R-1', 'build', 'More', 'backend-dev', 'ready',"
                  " 'task/T-80', 'po', 'now')")
        c.commit()
    p = card_of(f, f.post("/tasks/T-1/merge-request"))
    assert p["acceptance"] == [{"item": "R-0", "passed": 1, "total": 1},
                               {"item": "R-1", "passed": 0, "total": 2, "not_run": True}]
