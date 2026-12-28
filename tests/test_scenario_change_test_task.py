"""An approved change of an earlier scenario goes to the open test task of the item being built: that task writes the
new test, and its review is asked whether the test asks exactly what the quote asks."""

from pathlib import Path

import pytest

from moshpit.flow import scenario_change
from tests.flow_env import commit_in
from tests.scenario_change_env import (  # noqa: F401 - the fixtures
    NEW,
    QUOTE,
    UI,
    WHY,
    code_of,
    f,
    order,
)
from tests.test_acceptance_earlier import two_items  # noqa: F401 - the fixture

FOLDER = "tests/acceptance/R-0"
ASKS = "nothing weaker"


def prompts(f, role, task="T-2"):
    return [t for r, t in f.script.calls if r == role and task in t]


def set_status(f, tid, status):
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET status = ? WHERE id = ?", (status, tid))
        c.commit()


def change_row(f):
    return f.sql("SELECT * FROM scenario_change")[0]


async def also_changes_r0(client, text, tools):
    path = Path(client.options.cwd) / FOLDER / "test_add.py"
    commit_in(client.options.cwd, {f"{FOLDER}/test_add.py": path.read_text() + "\n# S1 says product now\n"})
    await tools.done("changed the test", [])


def test_the_open_test_task_gets_the_change_and_goes_back(f):
    order(f, by="person")
    assert change_row(f)["test_task"] == "T-2"
    text = f.until(lambda: [t for t in prompts(f, "test-agent") if "SC-1" in t], "the test task is sent back")[0]
    for words in (FOLDER, "S1", NEW["then"], "-2", WHY, QUOTE, "only"):
        assert words in text
    assert FOLDER in f.task("T-2")["owns"]


def test_the_review_of_the_new_tests_is_asked_the_one_question(f):
    f.script.on["test-agent"] = also_changes_r0
    order(f, by="person")
    text = f.until(lambda: [t for t in prompts(f, "reviewer") if ASKS in t], "the review of the changed tests")[0]
    assert QUOTE in text and NEW["then"] in text and "verdict changes" in text


def test_without_a_change_no_review_is_asked_it(f):
    assert prompts(f, "reviewer") and not [t for t in prompts(f, "reviewer") if ASKS in t]


def test_a_removed_scenario_is_said_to_be_removed(f):
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE scenario_set SET scenarios = json_insert(scenarios, '$[#]', json(?)) WHERE item_id = 'R-0'",
                  ('{"id": "S2", "title": "Zero", "given": "zero", "when": "added", "then": "zero"}',))
        c.commit()
    order(f, by="person", scenarios=({"id": "S2", "removed": True},))
    assert "S2 is removed: delete its tests" in f.task("T-2")["description"]


def test_an_order_that_waits_for_a_person_changes_no_task_until_the_yes(f):
    out = order(f)  # a lead's order in a supervised project
    assert "SC-1" not in f.task("T-2")["description"]
    f.ok(f.c.post(f"{f.p}/approvals/{out['approval_id']}/decide", json={"outcome": "approve"}, headers=UI))
    f.until(lambda: [t for t in prompts(f, "test-agent") if "SC-1" in t], "the test task is sent back")


def test_a_test_task_that_is_still_being_written_is_not_moved(f):
    set_status(f, "T-2", "building")
    order(f, by="person")
    assert "SC-1" in f.task("T-2")["description"] and f.task("T-2")["status"] == "building"


@pytest.mark.parametrize("status", ["done", "cancelled"])
def test_with_no_open_test_task_the_order_is_refused_and_says_what_is_left(f, status):
    set_status(f, "T-2", status)
    assert code_of(lambda: order(f, by="person")) == "NO_OPEN_TEST_TASK"
    with pytest.raises(Exception, match="a person can waive"):
        order(f, by="person")
    assert not f.sql("SELECT * FROM scenario_change")


def test_a_yes_after_the_test_task_closed_withdraws_the_change(f):
    out = order(f)
    set_status(f, "T-2", "done")
    f.ok(f.c.post(f"{f.p}/approvals/{out['approval_id']}/decide", json={"outcome": "approve"}, headers=UI))
    assert change_row(f)["status"] == "withdrawn"


@pytest.mark.parametrize("ordered", [True, False])
def test_the_test_task_may_change_the_folder_of_an_ordered_change_only(f, ordered):
    if ordered:
        order(f, by="person")
    with f.c.app.state.flow.conn() as c:
        folders = scenario_change.test_folders(c, "demo", "T-2", "tests/acceptance/R-1/")
        other = scenario_change.test_folders(c, "demo", "T-91", "tests/acceptance/R-9/")
    assert folders == (("tests/acceptance/R-1/", f"{FOLDER}/") if ordered else ("tests/acceptance/R-1/",))
    assert other == ("tests/acceptance/R-9/",)


def test_the_merge_of_the_test_task_does_not_refuse_the_folder_of_the_change(f):
    f.script.on["test-agent"] = also_changes_r0
    order(f, by="person")
    f.until(lambda: f.git("diff", "main...task/T-2", "--", FOLDER), "the changed test is committed")
    f.wait_task("T-2", "review")
    f.until(lambda: len(f.get("/tasks/T-2/checks").json()["reviews"]) > 1, "the new review")
    set_status(f, "T-1", "done")  # tests merge after the code
    r = f.post("/tasks/T-2/merge-request")
    assert "another item" not in r.text, r.text
