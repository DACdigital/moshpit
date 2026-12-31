"""The merge of a code task with a wanted change: the old tests of the earlier item may fail only in the named
scenarios, the new tests must pass on the built code, and the merge takes them and the new scenarios to main."""

import json
from pathlib import Path

import pytest

from tests.flow_env import commit_in
from tests.scenario_change_env import NEW, order
from tests.scenario_change_env import f  # noqa: F401 - the fixture
from tests.test_acceptance_earlier import R0_TESTS, two_items  # noqa: F401 - the fixture it needs

FOLDER = "tests/acceptance/R-0"
NEW_TESTS = R0_TESTS.replace("-2)", "2)")  # what the changed S1 asks for: the built code (abs) does it
ZERO = """import unittest
import add
class T(unittest.TestCase):
    def test_s2_opposites(self):
        self.assertEqual(add.add(2, -2), 0)
"""  # the built code gives 4
GONE = {"id": "S2", "removed": True}


def writes(f, files, remove=()):
    """The test-agent's script: main merged in (when it moved), `remove` deleted and `files` committed."""
    async def fn(client, text, tools):
        tree = Path(client.options.cwd)
        f.git("-C", str(tree), "merge", "--no-edit", "-q", "main")
        for name in remove:
            f.git("-C", str(tree), "rm", "-q", name)
        commit_in(tree, files, "the new tests")
        await tools.done("changed the tests", [])

    f.script.on["test-agent"] = fn


def second_scenario(f):
    """R-0 gets an S2 on main that the built code breaks."""
    commit_in(f.repo, {f"{FOLDER}/test_zero.py": ZERO}, "S2 of R-0")
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE scenario_set SET scenarios = json_insert(scenarios, '$[#]', json(?)) WHERE item_id = 'R-0'",
                  (json.dumps({"id": "S2", "title": "Opposites", "covers": [], "given": "2 and -2", "when": "added",
                               "then": "zero"}),))
        c.commit()


def change(f, *scenarios):
    """Ordered by a person, written by the test-agent, reviewed."""
    order(f, by="person", **({"scenarios": scenarios} if scenarios else {}))
    f.until(lambda: f.sql("SELECT 1 FROM run WHERE task_id = 'T-2' AND status = 'running'") == []
            and len(f.get("/tasks/T-2/checks").json()["reviews"]) > 1, "the review of the new tests")
    f.wait_task("T-2", "review")


def request(f, tid="T-1"):
    return f.post(f"/tasks/{tid}/merge-request")


def merge(f, tid="T-1"):
    gate = f.ok(request(f, tid), 201)["approval"]
    f.ok(f.decide(gate["id"]))
    f.wait_task(tid, "done")
    return gate


def on_main(f, path):
    return f.git("show", f"main:{path}")


def held(f):
    row = f.sql("SELECT status, scenarios FROM scenario_set WHERE item_id = 'R-0'")[0]
    return row["status"], [s["id"] for s in json.loads(row["scenarios"])]


def test_the_merge_takes_the_new_tests_and_scenarios_to_main(f):
    writes(f, {f"{FOLDER}/test_add.py": NEW_TESTS})
    change(f)
    gate = merge(f)
    assert [c["id"] for c in gate["payload"]["scenario_changes"]] == ["SC-1"]
    assert on_main(f, f"{FOLDER}/test_add.py") == NEW_TESTS.strip()
    assert NEW["then"] in on_main(f, ".moshpit/scenarios/R-0.md")
    [row] = f.sql("SELECT scenarios FROM scenario_set WHERE item_id = 'R-0'")
    assert json.loads(row["scenarios"])[0]["then"] == NEW["then"]
    assert f.sql("SELECT status FROM scenario_change")[0]["status"] == "merged"
    assert f.git("status", "--porcelain", "--untracked-files=no") == ""
    merge(f, "T-2")  # the test task follows the code, with the same folder as main
    assert on_main(f, f"{FOLDER}/test_add.py") == NEW_TESTS.strip()


@pytest.mark.parametrize("tests", [
    R0_TESTS + "# still the old sum\n",
    NEW_TESTS.replace("    def test_", "    @unittest.skip('later')\n    def test_"),
    NEW_TESTS.replace("def test_s1", "def test_other"),
], ids=["asks the old thing", "skipped", "gone"])
def test_a_named_scenario_must_be_there_run_and_pass(f, tests):
    writes(f, {f"{FOLDER}/test_add.py": tests})
    change(f)
    r = request(f)
    assert r.status_code == 409 and "R-0 S1" in r.json()["error"]["message"], r.text
    assert not f.approvals("merge")


def test_a_scenario_the_order_does_not_name_must_still_pass(f):
    second_scenario(f)
    writes(f, {f"{FOLDER}/test_add.py": NEW_TESTS, f"{FOLDER}/test_zero.py": ZERO.replace("), 0)", "), 4)")})
    change(f)
    r = request(f)
    assert r.status_code == 409 and "R-0 S2" in r.json()["error"]["message"], r.text  # its old test judges it
    assert "R-0 S1" not in r.json()["error"]["message"]


def test_a_removed_scenario_leaves_main(f):
    second_scenario(f)
    writes(f, {f"{FOLDER}/test_add.py": NEW_TESTS}, remove=[f"{FOLDER}/test_zero.py"])
    change(f, NEW, GONE)
    merge(f)
    assert held(f) == ("approved", ["S1"])
    assert "test_zero" not in f.git("ls-tree", "--name-only", "main", f"{FOLDER}/")
    assert "## S2" not in on_main(f, ".moshpit/scenarios/R-0.md")


def test_the_card_counts_a_changed_scenario_that_passed_and_drops_a_removed_one(f):
    """S1 is renamed and S2 removed: the renamed one ran under the new tests and passed, so it counts; the removed one
    leaves the total, so the card reads one of one, not zero of two."""
    second_scenario(f)
    writes(f, {f"{FOLDER}/test_add.py": NEW_TESTS}, remove=[f"{FOLDER}/test_zero.py"])
    change(f, NEW, GONE)
    gate = f.ok(request(f), 201)["approval"]
    assert gate["payload"]["acceptance"] == [{"item": "R-1", "passed": 2, "total": 2, "own": True},
                                              {"item": "R-0", "passed": 1, "total": 1}]


def test_an_item_with_no_scenario_left_is_not_checked_any_more(f):
    writes(f, {"tests/acceptance/R-1/notes.txt": "R-0 has no tests left\n"}, remove=[f"{FOLDER}/test_add.py"])
    change(f, {"id": "S1", "removed": True})
    gate = merge(f)
    assert held(f) == ("skipped", [])
    assert gate["payload"]["acceptance"] == [{"item": "R-1", "passed": 2, "total": 2, "own": True}]  # R-0 has no line
    merge(f, "T-2")


def test_a_change_that_is_not_what_the_gate_was_checked_with_is_not_merged(f):
    writes(f, {f"{FOLDER}/test_add.py": NEW_TESTS})
    change(f)
    gate = f.ok(request(f), 201)["approval"]
    before = f.git("rev-parse", "main")
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE scenario_change SET status = 'rejected'")
        c.commit()
    f.decide(gate["id"])
    f.until(lambda: f.sql("SELECT 1 FROM audit_event WHERE detail LIKE '%scenario change%changed%'"), "refused")
    assert f.git("rev-parse", "main") == before and f.task("T-1")["status"] != "done"


def test_the_test_task_may_not_take_a_change_to_main_without_the_code(f):
    writes(f, {f"{FOLDER}/test_add.py": NEW_TESTS})
    change(f)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET status = 'cancelled' WHERE id = 'T-1'")
        c.execute("UPDATE task SET status = 'done', id = id WHERE id = 'T-90'")
        c.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, role_id, status, branch, created_by,"
                  " created_at) VALUES ('demo', 'T-3', 'T-3', 'R-1', 'build', 'More', 'backend-dev', 'done', 'task/T-3',"
                  " 'po', 'now')")
        c.commit()
    r = request(f, "T-2")
    assert r.status_code == 409 and "acceptance file of another item changed" in r.text, r.text


def test_after_the_merge_the_test_task_may_not_change_that_folder_again(f):
    writes(f, {f"{FOLDER}/test_add.py": NEW_TESTS})
    change(f)
    merge(f)
    tree = Path(f.task("T-2")["worktree_path"])
    commit_in(tree, {f"{FOLDER}/test_add.py": NEW_TESTS.replace("2)", "add.add(-1, -1))")}, "weaker")
    r = request(f, "T-2")
    assert r.status_code == 409 and "acceptance file of another item changed" in r.text, r.text


TWICE = """import unittest
import add
class T(unittest.TestCase):
    def test_s1_doubles_below_zero(self):
        self.assertEqual(add.add(-2, -2), -4)
"""  # the built code gives 4


def another_item(f):
    """R-2 is built too, and the built code breaks it."""
    (f.repo / "tests" / "acceptance" / "R-2").mkdir(parents=True)
    commit_in(f.repo, {"tests/acceptance/R-2/test_twice.py": TWICE}, "R-2 is built")
    with f.c.app.state.flow.conn() as c:
        c.execute("INSERT INTO scenario_set (project_id, item_id, status, scenarios, test_task_id, updated_at) VALUES"
                  " ('demo', 'R-2', 'approved', ?, 'T-93', 'now')",
                  (json.dumps([{"id": "S1", "title": "Twice", "covers": [], "given": "-2 and -2", "when": "added",
                                "then": "-4"}]),))
        for tid, role in (("T-92", "backend-dev"), ("T-93", "test-agent")):
            c.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, role_id, status, branch,"
                      " created_by, created_at) VALUES ('demo', ?, ?, 'R-2', 'build', 'Old', ?, 'done', ?, 'po', 'now')",
                      (tid, tid, role, f"task/{tid}"))
        c.commit()


def test_one_task_changes_scenarios_of_several_earlier_items(f):
    another_item(f)
    writes(f, {f"{FOLDER}/test_add.py": NEW_TESTS,
               "tests/acceptance/R-2/test_twice.py": TWICE.replace("-4)", "4)")})
    order(f, by="person")
    order(f, by="person", item="R-2")
    f.until(lambda: f.sql("SELECT 1 FROM run WHERE task_id = 'T-2' AND status = 'running'") == []
            and len(f.get("/tasks/T-2/checks").json()["reviews"]) > 1, "the review of the new tests")
    f.wait_task("T-2", "review")
    gate = merge(f)
    assert [c["item"] for c in gate["payload"]["scenario_changes"]] == ["R-0", "R-2"]
    assert on_main(f, f"{FOLDER}/test_add.py") == NEW_TESTS.strip()
    assert "add(-2, -2), 4)" in on_main(f, "tests/acceptance/R-2/test_twice.py")
    assert f.git("log", "--format=%s", "-1", "main").startswith("Merge task/T-1:")  # one merge holds it all
    merge(f, "T-2")


HELPER = """import unittest
import add
class T(unittest.TestCase):
    def test_helper(self):
        self.assertEqual(add.add(5, -5), 0)
"""  # no scenario is named after it, and the built code gives 10


def test_a_failing_test_that_is_no_scenario_is_not_excused(f):
    second_scenario(f)  # and here every scenario passes on the built code: only the helper test fails
    commit_in(f.repo, {f"{FOLDER}/test_add.py": NEW_TESTS, f"{FOLDER}/test_zero.py": ZERO.replace("), 0)", "), 4)"),
                       f"{FOLDER}/test_helper.py": HELPER}, "R-0 as it is now")
    writes(f, {"tests/acceptance/R-1/notes.txt": "S2 goes\n"},
           remove=[f"{FOLDER}/test_zero.py", f"{FOLDER}/test_helper.py"])
    change(f, GONE)
    r = request(f)
    assert r.status_code == 409 and "R-0" in r.json()["error"]["message"], r.text
