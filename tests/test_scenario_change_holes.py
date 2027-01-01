"""Ways an order, its hand-over to the test task and its open cards went wrong."""

import pytest

from moshpit.flow import scenario_change
from moshpit.gates.autonomy import set_autonomy
from moshpit.gates.errors import GateError
from tests.scenario_change_env import UI, code_of, order
from tests.scenario_change_env import f  # noqa: F401 - the fixture
from tests.test_acceptance_earlier import two_items  # noqa: F401 - the fixture it needs
from tests.test_scenario_change_card import gate_of_a_change
from tests.test_scenario_change_merge import FOLDER, NEW_TESTS, writes


def pending(f):
    """The merge of T-1 still waits for the new tests of its change."""
    with f.c.app.state.flow.conn() as c:
        project = dict(c.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
        try:
            scenario_change.new_tests(c, project, "T-1")
        except GateError as e:
            return e.code == scenario_change.PENDING
    return False


def change_row(f):
    return f.sql("SELECT * FROM scenario_change")[0]


def test_a_review_from_before_the_order_is_no_review_of_the_new_tests(f):
    f.ok(f.c.post("/v1/stop-all", headers=UI))  # the test task cannot be sent back yet: its old review stands
    order(f, by="person")
    assert pending(f)


def test_a_second_order_for_the_same_item_is_refused_whichever_task_asks(f):
    order(f, by="person")
    with f.c.app.state.flow.conn() as c:
        c.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, role_id, status, branch, created_by,"
                  " created_at) VALUES ('demo', 'T-3', 'T-3', 'R-1', 'build', 'More', 'backend-dev', 'ready', 'task/T-3',"
                  " 'po', 'now')")
        c.commit()
    with pytest.raises(GateError) as e:  # two orders in one folder would wait for each other
        order(f, by="person", tid="T-3")
    assert e.value.code == "CHANGE_OPEN" and "T-1" in e.value.message


def cancel(f):
    f.ok(f.post("/tasks/T-1/transition", {"to": "cancelled"}))


def withdraw(f):
    f.ok(f.c.post(f"{f.p}/scenario-changes/SC-1/withdraw", headers=UI))


@pytest.mark.parametrize("end", [cancel, withdraw], ids=["the code task is cancelled", "a person withdraws it"])
def test_a_change_that_ends_without_a_merge_is_undone_by_the_test_task(f, end):
    writes(f, {f"{FOLDER}/test_add.py": NEW_TESTS})
    order(f, by="person")
    f.until(lambda: len(f.get("/tasks/T-2/checks").json()["reviews"]) > 1, "the review of the changed tests")
    f.wait_task("T-2", "review")
    end(f)
    f.until(lambda: change_row(f)["status"] == "withdrawn", "withdrawn")
    text = f.until(lambda: [t for r, t in f.script.calls if r == "test-agent" and "SC-1 is withdrawn" in t], "told")[0]
    assert "undo" in text and "tests/acceptance/R-0/" in text
    assert code_of(lambda: withdraw_again(f)) == "NOT_OPEN"


def withdraw_again(f):
    with f.c.app.state.flow.conn() as c:
        f.c.app.state.flow.withdraw_scenario_change(c, "demo", "SC-1")


def test_a_program_cannot_withdraw_a_change(f):
    order(f, by="person")
    assert f.c.post(f"{f.p}/scenario-changes/SC-1/withdraw").status_code == 403
    assert change_row(f)["status"] == "approved"


def test_an_open_merge_with_a_change_returns_to_the_person_with_supervision(f):
    gate = gate_of_a_change(f, ("merge", "lead", None, None), autonomy="autonomous")
    assert gate["mode"] == "lead"
    flow = f.c.app.state.flow
    with flow.conn() as c:
        out = set_autonomy(c, flow.bus, "demo", "supervised", actor_id="person")
    assert gate["id"] in out["returned_to_human"]
    assert f.get(f"/approvals/{gate['id']}").json()["mode"] == "human"


PYTEST_PASSED = """tests/acceptance/R-0/test_add.py .                  [ 50%]
tests/test_unit.py F                                  [100%]
FAILED tests/test_unit.py::test_x - AssertionError"""


@pytest.mark.parametrize("log,said", [
    (PYTEST_PASSED, False),
    ("FAILED tests/acceptance/R-0/test_add.py::T::test_s1 - AssertionError", True),
    ("ERROR tests/acceptance/R-0/test_add.py - ImportError", True),
    ('Traceback (most recent call last):\n  File "/tmp/x/tests/acceptance/R-0/test_add.py", line 5, in test_s1', True),
])
def test_only_a_line_that_reports_a_failure_names_an_item(f, log, said):
    with f.c.app.state.flow.conn() as c:
        text = scenario_change.hint(c, "demo", {"id": "T-1", "item_id": "R-1"}, log)
    assert ("moshpit_scenario_change" in text) is said


def test_with_a_change_open_the_hint_names_the_test_task_and_offers_nothing(f):
    order(f, by="person")
    with f.c.app.state.flow.conn() as c:
        text = scenario_change.hint(c, "demo", {"id": "T-1", "item_id": "R-1"},
                                    "FAILED tests/acceptance/R-0/test_add.py::T::test_s1")
    assert "T-2" in text and "moshpit_scenario_change" not in text


def test_withdrawing_an_order_that_waits_for_a_person_closes_its_card(f):
    out = order(f)  # by the lead in a supervised project
    withdraw(f)
    assert f.get(f"/approvals/{out['approval_id']}").json()["status"] == "withdrawn"
    assert change_row(f)["status"] == "withdrawn"
    assert not [t for r, t in f.script.calls if r == "test-agent" and "is withdrawn" in t]


def test_a_test_task_stuck_on_red_tests_still_gets_the_change(f):
    f.c.portal.call(f.c.app.state.flow.review_step_failed, "demo", "T-2", "MERGE_CHECK", "red on the merged code",
                    "tests_red")
    f.wait_task("T-2", "stuck")
    order(f, by="person")
    f.until(lambda: [t for r, t in f.script.calls if r == "test-agent" and "wanted change of an earlier" in t], "told")
