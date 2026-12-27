"""The merge check also runs the acceptance tests of the items that are already on main. A unittest project: item R-0 is
built and tested on main, R-1 is being built."""

from pathlib import Path

import pytest

from tests.command_store import set_command
from tests.flow_env import builder, commit_in
from tests.test_acceptance import S1, S2, approve_all, to_scenario_gate

# R-0 S1 holds for a real sum only; R-1's scenarios (1+2 and 0+0) also hold for a sum of absolute values
R0_TESTS = """import unittest
import add
class T(unittest.TestCase):
    def test_s1_adds_negative_numbers(self):
        self.assertEqual(add.add(-1, -1), -2)
"""
R1_TESTS = """import unittest
import add
class T(unittest.TestCase):
    def test_s1_adds(self):
        self.assertEqual(add.add(1, 2), 3)
    def test_s2_adds_zeros(self):
        self.assertEqual(add.add(0, 0), 0)
"""
R0_SCENARIO = '[{"id": "S1", "title": "Negative numbers", "covers": [1]}]'
KEEPS = "def add(a, b):\n    return a + b  # R-1\n"
BREAKS = "def add(a, b):\n    return abs(a) + abs(b)\n"


async def writes_r1_tests(client, text, tools):
    if text.startswith("Task"):
        (Path(client.options.cwd) / "tests" / "acceptance" / "R-1").mkdir(parents=True)
        commit_in(client.options.cwd, {"tests/acceptance/R-1/test_add.py": R1_TESTS})
        await tools.done("wrote the tests", [])


@pytest.fixture
def two_items(build_api, repo):
    client, f = build_api(acceptance=True)
    with client:
        (repo / "tests" / "acceptance" / "R-0").mkdir(parents=True)
        commit_in(repo, {"test_ok.py": "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
                         "add.py": "def add(a, b):\n    return a + b\n",
                         "tests/acceptance/R-0/test_add.py": R0_TESTS}, "R-0 is built")

        async def po(client, text, tools):
            await tools.scenarios_write("R-1", [S1, S2], None)
        f.script.on.update({"po-agent": po, "reviewer": approve_all, "test-agent": writes_r1_tests})
        with f.c.app.state.flow.conn() as c:
            set_command(c, "test", "python3 -m unittest")
            c.execute("INSERT INTO scenario_set (project_id, item_id, status, scenarios, test_task_id, updated_at)"
                      " VALUES ('demo', 'R-0', 'approved', ?, 'T-91', 'now')", (R0_SCENARIO,))
            for tid, role in (("T-90", "backend-dev"), ("T-91", "test-agent")):
                c.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, role_id, status, branch,"
                          " created_by, created_at) VALUES ('demo', ?, ?, 'R-0', 'build', 'Old', ?, 'done', ?, 'po', 'now')",
                          (tid, tid, role, f"task/{tid}"))
            c.commit()
        yield f


def merge_r1(f, code):
    """R-1 built as `code` and its tests reviewed; returns the answer to the merge request of its code task."""
    f.script.on["backend-dev"] = builder({"add.py": code})
    f.ok(f.decide(to_scenario_gate(f)["id"]))
    for tid in ("T-1", "T-2"):
        f.ok(f.post(f"/tasks/{tid}/assign"), 201)
        f.wait_task(tid, "review")
        f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], f"review of {tid}")
    return f.post("/tasks/T-1/merge-request")


def test_a_later_item_that_breaks_an_earlier_one_is_refused_and_told_which(two_items):
    f = two_items
    r = merge_r1(f, BREAKS)
    err = r.json()["error"]
    assert r.status_code == 409 and err["code"] == "MERGE_CHECK", r.text
    for words in ("R-0", "S1", "Negative numbers", "-2", "tests/acceptance/R-0/", "must not change"):
        assert words in err["message"]
    assert not f.approvals("merge")
    # a run of an unmerged branch is not R-0's own result
    assert not (Path(f.c.app.state.runs.data_dir) / "evidence" / "demo" / "R-0").exists()


def test_a_later_item_that_keeps_the_earlier_one_green_gets_its_gate(two_items):
    f = two_items
    f.ok(merge_r1(f, KEEPS), 201)
    assert (Path(f.c.app.state.runs.data_dir) / "earlier" / "demo" / "R-0" / "S1").is_dir()  # it did run
