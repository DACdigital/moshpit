"""The test task goes last: its tests are not run on its branch alone, it waits for the code, and its merge check is
its test result. The project's test command here also collects the acceptance tests, so it is red without the code."""

import json
from pathlib import Path

import pytest

from moshpit import stops
from moshpit.flow import next_action
from tests.flow_env import GOOD_ADD, builder, commit_in
from tests.test_acceptance import acc, approve_all, to_scenario_gate, writes_tests  # noqa: F401 - acc is a fixture
from tests.test_judged_together import OUTCOMES, PASSING, ask, both_in_review, gate_of, merged

# red while the acceptance tests are there and the code is not
CHECK = f"""import pathlib, sys
ok = not pathlib.Path("{OUTCOMES}").exists() or "# built" in pathlib.Path("add.py").read_text()
sys.exit(0 if ok else 1)
"""


@pytest.fixture
def both(acc):  # noqa: F811
    commit_in(acc.repo, {"check.py": CHECK}, "the test command collects the acceptance tests")
    return acc


def results(f, tid="T-2"):
    return f.sql("SELECT outcome, commit_sha FROM test_result WHERE task_id = ? AND kind = 'tests'", tid)


def test_the_test_task_waits_for_the_code_and_its_merge_check_is_its_test_result(both):
    f = both
    prompts = []

    async def reviewer(client, text, tools):
        prompts.append(text)
        await tools.review_report("approve", "ok", [])
    both_in_review(f, reviewer=reviewer)
    assert f.task("T-2")["status"] == "review" and results(f) == []
    assert "not run on this branch" in prompts[1] and "not run on this branch" not in prompts[0]
    err = ask(f, "T-2").json()["error"]
    assert err["code"] == "ACCEPTANCE_PENDING" and "T-1" in err["message"]
    assert merged(f, gate_of(f))["outcome"] == "merged"
    gate = gate_of(f, "T-2")
    assert results(f) == [{"outcome": "pass", "commit_sha": f.git("rev-parse", "task/T-2")}]
    scenarios = f.get("/acceptance/items/R-1").json()["scenarios"]
    assert {s["task_id"] for s in scenarios} == {"T-2"}  # the scenarios ran again, on main with the tests
    assert merged(f, gate)["outcome"] == "merged"
    f.git("checkout", "-q", "main")
    assert (f.repo / OUTCOMES).exists()


@pytest.mark.parametrize("broken", ["test command", "scenario"])
def test_a_red_merge_check_is_stored_as_a_failed_test_result(both, broken):
    f = both

    async def stays(pid, tid, text):  # as a task that is in review after the refusal
        pass
    f.c.app.state.flow._send_back = stays
    both_in_review(f)
    assert merged(f, gate_of(f))["outcome"] == "merged"
    if broken == "test command":
        commit_in(f.repo, {"add.py": "def add(a, b):\n    return a + b\n"}, "the code is gone")
    else:
        commit_in(f.repo, {"fake_accept.py": "raise SystemExit(1)\n"}, "the acceptance run fails")
    assert ask(f, "T-2").json()["error"]["code"] == "MERGE_CHECK"
    assert [r["outcome"] for r in results(f)] == ["fail"]


def test_a_test_agent_task_that_does_not_write_the_item_tests_is_run_on_its_branch(both):
    f = both
    original = f.post

    def post(path, *args, **kw):
        if path == "/tasks/T-1/assign":
            with f.c.app.state.flow.conn() as c:
                c.execute("UPDATE task SET role_id = 'test-agent' WHERE id = 'T-1'")
                c.commit()
        return original(path, *args, **kw)
    f.post = post
    write = writes_tests(PASSING)

    async def tester(client, text, tools):
        if Path(client.options.cwd).name != "T-1":
            await write(client, text, tools)
        elif text.startswith("Task"):
            commit_in(client.options.cwd, {"add.py": GOOD_ADD + "# built\n"})
            await tools.done("built", [])
    both_in_review(f, tester=tester)
    assert [r["outcome"] for r in results(f, "T-1")] == ["pass"]


def test_after_a_restart_the_dispatch_pass_asks_for_the_tests_merge(both):
    f = both
    flow = f.c.app.state.flow
    both_in_review(f)
    assert merged(f, gate_of(f))["outcome"] == "merged"
    assert not f.approvals("merge")
    flow.auto_merge_request = True  # as after a restart: nothing else will ask
    flow.dispatcher.tick_s = 0.05
    f.c.portal.call(flow.dispatcher.start)
    try:
        gate = f.until(lambda: f.approvals("merge"), "the test task's merge gate")[0]
        assert gate["task_id"] == "T-2"
        with flow.conn() as c:  # closed with no decision: the pass does not raise it again
            c.execute("UPDATE approval SET status = 'expired' WHERE id = ?", (gate["id"],))
            c.commit()
        f.c.portal.call(flow.dispatcher.run_pass, "demo")
        f.c.portal.call(flow.dispatcher.run_pass, "demo")
        assert not f.approvals("merge")
    finally:
        f.c.portal.call(flow.dispatcher.stop)


def test_a_test_task_sent_back_by_moshpit_is_reviewed_again_and_the_code_asks(acc):
    f = acc
    flow = f.c.app.state.flow
    runs, asked = [], []

    async def tester(client, text, tools):
        if text.startswith("Task"):
            runs.append(1)
            (Path(client.options.cwd) / "tests/acceptance/R-1").mkdir(parents=True, exist_ok=True)
            commit_in(client.options.cwd, {"tests/acceptance/R-1/outcomes.json": json.dumps({"S1": "pass", "S2": "pass"}),
                                           "tests/acceptance/R-1/round.txt": str(len(runs))})
            await tools.done("wrote the tests", [])

    async def fake(pid, tid):
        asked.append(tid)
    flow.auto_merge_request = True
    flow._auto_merge_request = fake
    f.script.on["reviewer"] = approve_all
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD + "# built\n"})
    f.script.on["test-agent"] = tester
    f.ok(f.decide(to_scenario_gate(f)["id"]))
    for tid in ("T-1", "T-2"):
        f.ok(f.post(f"/tasks/{tid}/assign"), 201)
        f.wait_task(tid, "review")
        f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], f"the review of {tid}")
    f.until(lambda: "T-1" in asked, "T-1 asked")
    before = asked.count("T-1")
    f.c.portal.call(flow._send_back, "demo", "T-2", "Fix the tests.")
    f.until(lambda: len(f.get("/tasks/T-2/checks").json()["reviews"]) == 2, "the second review of T-2")
    f.until(lambda: asked.count("T-1") > before, "T-1 asks again")


def reviews_of(f, tid):
    return len(f.get(f"/tasks/{tid}/checks").json()["reviews"])


def test_a_late_commit_of_the_tests_is_reviewed_by_the_pass(acc):
    f = acc
    both_in_review(f)
    f.c.portal.call(f.c.app.state.flow.acceptance_step, "demo")
    assert reviews_of(f, "T-2") == 1  # reviewed commit: nothing to do
    folder = f.sql("SELECT worktree_path FROM task WHERE id = 'T-2'")[0]["worktree_path"]
    commit_in(folder, {"tests/acceptance/R-1/late.txt": "more"}, "late")
    f.c.portal.call(f.c.app.state.flow.acceptance_step, "demo")
    f.until(lambda: reviews_of(f, "T-2") == 2, "the review of the late commit")


def test_tests_back_in_review_with_the_reviewed_commit_ask_for_the_code_again(acc):
    f = acc
    flow = f.c.app.state.flow
    both_in_review(f)
    asked = []

    async def fake(pid, tid):
        asked.append(tid)
    flow.auto_merge_request = True
    flow._auto_merge_request = fake
    f.c.portal.call(flow.review_step_failed, "demo", "T-2", "TEST_FAILURES", "three failed runs")
    assert f.task("T-2")["status"] == "stuck"
    f.ok(f.post("/tasks/T-2/retry-review"))
    f.until(lambda: "T-1" in asked, "the code asks again")
    assert reviews_of(f, "T-2") == 1


def late_commit_of_the_tests(f):
    folder = f.sql("SELECT worktree_path FROM task WHERE id = 'T-2'")[0]["worktree_path"]
    commit_in(folder, {"tests/acceptance/R-1/late.txt": "more"}, "late")


def code_merged_and_a_late_commit(f):
    both_in_review(f)
    assert merged(f, gate_of(f))["outcome"] == "merged"
    late_commit_of_the_tests(f)


@pytest.mark.parametrize("after", ["a start", "a pause"])
def test_a_merge_request_of_moshpit_for_a_late_commit_of_the_tests_comes_after_its_review(acc, after):
    f = acc
    flow = f.c.app.state.flow
    code_merged_and_a_late_commit(f)
    flow.auto_merge_request = True
    if after == "a pause":
        f.ok(f.post("/build/dispatcher/pause", {"reason": "wait"}))
    f.c.portal.call(flow._ask_left_merges)
    if after == "a pause":
        f.until(lambda: f.sql("SELECT 1 FROM held_step WHERE step = '_auto_merge_request'"), "the kept request")
        assert reviews_of(f, "T-2") == 1
        f.ok(f.post("/build/dispatcher/resume", {"reason": "go"}))
    gate = f.until(lambda: f.approvals("merge"), "the gate of the tests")[0]
    assert gate["task_id"] == "T-2" and gate["payload"]["head"] == f.git("rev-parse", "task/T-2").strip()
    assert reviews_of(f, "T-2") == 2
    raised = f.sql("SELECT id FROM audit_event WHERE action = 'raised approval' AND object_id = ?", gate["id"])[0]["id"]
    read = f.sql("SELECT id FROM audit_event WHERE action = 'reported review' AND object_id = 'T-2' ORDER BY id")
    assert len(read) == 2 and read[1]["id"] < raised
    assert not f.sql("SELECT 1 FROM held_step")


def test_a_person_may_ask_for_the_merge_of_a_late_commit_of_the_tests(acc):
    f = acc
    code_merged_and_a_late_commit(f)
    assert gate_of(f, "T-2")["payload"]["head"] == f.git("rev-parse", "task/T-2").strip()
    assert reviews_of(f, "T-2") == 1


def test_a_paused_review_of_the_tests_is_queued_once_and_runs_after_resume(acc):
    f = acc
    flow = f.c.app.state.flow
    both_in_review(f)
    f.ok(f.post("/build/dispatcher/pause", {"reason": "wait"}))
    late_commit_of_the_tests(f)
    f.c.portal.call(flow.acceptance_step, "demo")
    f.until(lambda: not flow.background, "the step ends")
    assert len(f.sql("SELECT 1 FROM audit_event WHERE action = 'queued start'")) == 1 and reviews_of(f, "T-2") == 1
    f.ok(f.post("/build/dispatcher/resume", {"reason": "go"}))
    f.until(lambda: reviews_of(f, "T-2") == 2 and not flow.background, "the queued review")


def test_the_pass_starts_no_review_of_stopped_tests(acc):
    f = acc
    flow = f.c.app.state.flow
    both_in_review(f)
    with flow.conn() as c:  # as after a person stopped the task's worker
        stops.stop_work(c, "demo", "T-2")
        c.commit()
    late_commit_of_the_tests(f)
    f.c.portal.call(flow.acceptance_step, "demo")
    f.until(lambda: not flow.background, "the step ends")
    assert not f.sql("SELECT 1 FROM audit_event WHERE action = 'review not started'")
    assert reviews_of(f, "T-2") == 1
    assert len(f.sql("SELECT 1 FROM audit_event WHERE object_id = 'T-2' AND action = 'started review'")) == 1


@pytest.mark.parametrize("code", ["open", "cancelled"])
def test_waiting_tests_are_left_off_the_stalled_list_only_while_code_is_open(acc, code):
    f = acc
    both_in_review(f)
    if code == "cancelled":
        f.ok(f.post("/tasks/T-1/transition", {"to": "cancelled"}))
    with f.c.app.state.flow.conn() as c:
        listed = [s["id"] for s in next_action.stalled(c, "demo", 0, {"T-2"})]
    assert ("T-2" in listed) == (code == "cancelled")
