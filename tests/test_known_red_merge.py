"""A task of a project with an accepted red test, from its check to its merge: the card and the audit log say what was
left out, and a merge that makes the test green takes it off the list. Real bubblewrap and kernel; no network."""

import pytest

from moshpit import sandbox, setup_guard
from moshpit.flow import first_tests
from tests.conftest import run_git
from tests.flow_env import builder, commit_in, make_api, make_project

REFUSED = setup_guard.refusal() if sandbox.available()[0] else sandbox.available()[1]
pytestmark = pytest.mark.skipif(REFUSED is not None, reason=str(REFUSED))

UI = {"Host": "127.0.0.1", "Sec-Fetch-Site": "same-origin"}
KNOWN = "test_pay.Pay.test_sum"
RED = "import unittest\n\n\nclass Pay(unittest.TestCase):\n    def test_sum(self):\n        self.assertEqual(1, 2)\n"


@pytest.fixture
def f(tmp_path, repo, monkeypatch):
    make_project(repo, test_command="python3 -m unittest")
    commit_in(repo, {"test_pay.py": RED}, "a red test")
    client, flow = make_api(tmp_path, repo, monkeypatch, existing_project=True, auto_review=False)
    with client:
        flow.ok(flow.c.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        flow.sign_discovery()
        flow.approve_design()
        app = flow.c.app.state
        with app.flow.conn() as c:  # as a project that came in by attaching its folder
            c.execute("INSERT INTO attach (id, name, repo_path, state, branch, commit_sha, created_at) VALUES"
                      " ('demo', 'Demo', ?, 'skipped', 'main', ?, '')", (str(repo), run_git(repo, "rev-parse", "HEAD")))
            c.commit()
        assert first_tests.run(app.db_path, app.bus, app.runs.data_dir, "demo")["red"] == [KNOWN]
        commit_in(repo, {"notes.txt": "x\n"}, "before the first task")  # no task yet: a new run replaces the stored one
        assert first_tests.run(app.db_path, app.bus, app.runs.data_dir, "demo")["commit"] == run_git(
            repo, "rev-parse", "HEAD").strip()
        flow.ok(flow.c.post("/v1/projects/demo/known-red", json={"names": [KNOWN]}, headers=UI))
        yield flow


@pytest.mark.parametrize(("fix", "card", "after"), [({}, [KNOWN], [KNOWN]),
                                                    ({"test_pay.py": RED.replace("(1, 2)", "(2, 2)")}, None, [])],
                         ids=["still red", "fixed"])
def test_from_the_task_check_to_the_merge(f, fix, card, after):
    f.plan_and_approve_specs()
    f.script.on["backend-dev"] = builder({"add.py": "def add(a, b):\n    return a + b\n", **fix})
    f.ok(f.post("/tasks/T-1/assign"), 201)
    f.wait_task("T-1", "review")
    assert f.ok(f.post("/tasks/T-1/checks/run"))["passed"]
    gate = f.ok(f.post("/tasks/T-1/merge-request"), 201)["approval"]
    assert gate["payload"].get("red_left_out") == card
    said = [r["action"] for r in f.sql("SELECT action FROM audit_event WHERE action LIKE '%left out'")]
    assert ("merge check passed, 1 red test accepted before left out" in said) == bool(card)
    results = f.ok(f.get("/tasks/T-1/checks"))["results"]
    assert results[-1]["outcome"] == "pass" and results[-1].get("left_out") == card
    assert f.ok(f.decide(gate["id"]))["effects"]["merge"]["outcome"] == "merged"
    assert f.ok(f.c.get("/v1/projects/demo/known-red", headers=UI))["accepted"] == after


@pytest.mark.parametrize("stored", [True, False], ids=["a stored run", "no run yet"])
def test_after_the_first_task_started_no_run_is_stored(f, stored):
    app = f.c.app.state
    f.plan_and_approve_specs()
    f.script.on["backend-dev"] = builder({"add.py": "def add(a, b):\n    return a + b\n"})
    f.ok(f.post("/tasks/T-1/assign"), 201)
    f.wait_task("T-1", "review")
    if not stored:
        with app.flow.conn() as c:
            c.execute("DELETE FROM first_test_run")
            c.commit()
    before = f.sql("SELECT commit_sha, ran_at FROM first_test_run")
    commit_in(f.repo, {"notes.txt": "y\n"}, "after the first task")
    assert first_tests.run(app.db_path, app.bus, app.runs.data_dir, "demo") is None
    assert [tuple(r.values()) for r in map(dict, f.sql("SELECT commit_sha, ran_at FROM first_test_run"))] == [
        tuple(dict(r).values()) for r in before]
    assert len(before) == int(stored)
