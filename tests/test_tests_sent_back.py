"""Who works again after a failed joint check: the code task or the test task, how often, and what happens to the test
task when the code is cancelled or the acceptance is waived."""

import asyncio
import json
import shutil
from pathlib import Path

import pytest

from moshpit import stops
from moshpit.flow import acceptance, next_action
from moshpit.gates import tasks
from moshpit.gates.errors import GateError
from moshpit.workers.mcp import build_tools
from tests.flow_env import GOOD_ADD, builder, commit_in
from tests.raised_gates import open_gate
from tests.test_acceptance import acc, approve_all, to_scenario_gate, waive, writes_tests  # noqa: F401 - acc is a fixture
from tests.test_judged_together import OUTCOMES, PASSING, both_in_review, folder_of, gate_of, merged, reviewed
from tests.tool_helpers import tool_names
from tests.waiting import until

RED = {"S1": "pass", "S2": "fail"}
UNTESTED = {"S1": "pass"}


@pytest.fixture
def f(acc):  # noqa: F811
    """`f.told`: the messages to the lead. `f.sent`: (task, text) of each send-back; the task is then set aside in
    review again, so that a test can ask once more. With `f.real` set the agent really works on it again."""
    flow = acc.c.app.state.flow
    acc.told, acc.sent, acc.real = [], [], False
    start = flow.get_mgr().start_run

    async def lead(pid, text, *args, **kw):
        acc.told.append(text)

    async def start_run(pid, agent, tid=None, prompt=None, **kw):
        if "was sent back to you" not in (prompt or ""):
            return await start(pid, agent, tid, prompt, **kw)
        acc.sent.append((tid, prompt))
        if acc.real:
            return await start(pid, agent, tid, prompt, **kw)
    flow._ask_lead, flow.get_mgr().start_run = lead, start_run
    return acc


def ask(f, tid="T-1"):
    f.c.portal.call(f.c.app.state.flow._auto_merge_request, "demo", tid)


def statuses(f):
    return f.task("T-1")["status"], f.task("T-2")["status"]


def change(f, sql, *args):
    with f.c.app.state.flow.conn() as c:
        c.execute(sql, args)
        c.commit()


def in_review_again(f, tid):
    change(f, "UPDATE task SET status = 'review' WHERE id = ?", tid)


def review_again(f, tid="T-2"):
    f.c.portal.call(f.c.app.state.flow.start_review, "demo", tid)
    f.until(lambda: len(f.sql("SELECT 1 FROM review WHERE task_id = ?", tid)) == 2, f"the new review of {tid}")


def spoil(f, how):
    """Make the reviewed branch of T-2 one that cannot be checked, or that leaves a scenario out."""
    if how == "conflict":
        (f.repo / OUTCOMES).parent.mkdir(parents=True)
        commit_in(f.repo, {OUTCOMES: "{}"}, "other")
    if how == "no tests":
        shutil.rmtree(folder_of(f, "T-2") + "/tests/acceptance")
        f.git("-C", folder_of(f, "T-2"), "commit", "-qam", "no tests")
        review_again(f)


@pytest.mark.parametrize("how,said", [("conflict", "conflicts in"), ("no tests", "does not hold"),
                                      ("no result", "no test named test_s2")])
def test_tests_that_cannot_judge_the_code_go_back_and_the_code_waits(f, how, said):
    both_in_review(f, UNTESTED if how == "no result" else PASSING)
    spoil(f, how)
    ask(f)
    assert statuses(f) == ("review", "building")
    [(tid, text)] = f.sent
    assert tid == "T-2" and said in text and "approved scenarios" in text


def test_a_failing_scenario_sends_the_code_back_and_the_third_failure_stops_it(f):
    both_in_review(f, RED)
    for _ in range(2):
        ask(f)
        assert statuses(f) == ("building", "review")
        in_review_again(f, "T-1")
    ask(f)
    assert statuses(f) == ("stuck", "review") and [t for t, _ in f.sent] == ["T-1", "T-1"]
    assert "T-1 is stuck" in f.told[-1] and "S2" in f.told[-1]


@pytest.mark.parametrize("then", ["other tests", "a person acted"])
def test_the_failures_of_the_code_count_only_for_the_same_tests_and_since_a_person_acted(f, then):
    both_in_review(f, RED)
    for _ in range(2):
        ask(f)
        in_review_again(f, "T-1")
    if then == "other tests":
        commit_in(folder_of(f, "T-2"), {OUTCOMES: json.dumps(RED | {"S3": "pass"})}, "more")
        review_again(f)
    else:
        f.ok(f.post("/tasks/T-1/transition", {"to": "stuck"}))
        f.ok(f.post("/tasks/T-1/transition", {"to": "building"}))
        in_review_again(f, "T-1")
        review_again(f, "T-1")  # a person sent it back: a new round
    ask(f)
    assert statuses(f) == ("building", "review")


def test_after_three_send_backs_of_the_tests_a_person_decides(f):
    both_in_review(f, UNTESTED)
    for _ in range(3):
        ask(f)
        assert statuses(f) == ("review", "building")
        in_review_again(f, "T-2")
    ask(f)
    assert statuses(f) == ("review", "stuck") and len(f.sent) == 3
    assert "T-2 is stuck" in f.told[-1]
    flow = f.c.app.state.flow
    with pytest.raises(Exception, match="a person decides"):
        f.c.portal.call(lambda: flow.retry_review("demo", "T-2", by="lead"))
    with flow.conn() as c:
        card = next_action.compute(c, "demo")["action"]
    assert (card["kind"], card["retry_task"], card["waive_item"]) == ("stuck", "T-2", "R-1")
    assert "went back 3 times" in card["detail"]
    flow.auto_merge_request = True
    f.ok(f.post("/tasks/T-2/retry-review"))
    f.until(lambda: len(f.sent) == 4, "the code asks by itself, and the count starts again")
    f.until(lambda: statuses(f) == ("review", "building"), "T-2 is with the test-agent")


def test_tests_sent_back_by_moshpit_are_fixed_reviewed_again_and_the_code_gets_its_gate(f):
    """Nobody asks by hand: the agents, the reviews and the automatic merge requests do it all."""
    f.real = f.c.app.state.flow.auto_merge_request = True

    async def tester(client, text, tools):
        if text.startswith("Task"):
            file = Path(client.options.cwd) / OUTCOMES
            fixed = file.exists()
            file.parent.mkdir(parents=True, exist_ok=True)
            commit_in(client.options.cwd, {OUTCOMES: json.dumps(PASSING if fixed else UNTESTED)})
            await tools.done("wrote the tests", [])
    f.script.on.update({"reviewer": approve_all, "backend-dev": builder({"add.py": GOOD_ADD + "# built\n"}),
                        "test-agent": tester})
    f.ok(f.decide(to_scenario_gate(f)["id"]))
    f.ok(f.post("/tasks/T-1/assign"), 201)
    reviewed(f, "T-1")
    f.ok(f.post("/tasks/T-2/assign"), 201)
    gate = gate_for(f, "T-1")
    assert [tid for tid, _ in f.sent] == ["T-2"] and "did not check every scenario" in f.sent[0][1]
    assert len(f.sql("SELECT 1 FROM review WHERE task_id = 'T-2'")) == 2
    assert gate["payload"]["tests_with"]["commit"] == f.git("rev-parse", "task/T-2")


@pytest.mark.parametrize("how", ["sent back", "stuck"])
def test_the_open_gate_of_the_code_is_withdrawn_when_the_tests_leave_review(f, how):
    both_in_review(f)
    gate = gate_of(f)
    flow = f.c.app.state.flow
    if how == "stuck":
        f.c.portal.call(flow.review_step_failed, "demo", "T-2", "REVIEW_ROUNDS", "too many rounds")
    else:
        f.c.portal.call(flow._send_back, "demo", "T-2", "changes")
    assert not f.approvals("merge")
    assert [a["id"] for a in f.approvals("merge", "withdrawn")] == [gate["id"]]


def test_two_code_tasks_that_find_the_same_fault_send_the_tests_back_once(f, monkeypatch):
    both_in_review(f, UNTESTED)
    look = acceptance.is_test_task

    def other_one_first(c, project, task):  # between the look at the task and the send-back
        change(f, "UPDATE task SET status = 'building' WHERE id = 'T-2'")
        return look(c, project, task)
    monkeypatch.setattr(acceptance, "is_test_task", other_one_first)
    assert f.c.portal.call(f.c.app.state.flow._send_back, "demo", "T-2", "x") == "unchanged"
    assert not f.sent


@pytest.mark.parametrize("why", ["scenario", "test command"])
def test_red_tests_on_the_merged_code_stop_the_test_task_and_never_go_to_the_test_agent(f, why):
    both_in_review(f)
    assert merged(f, gate_of(f))["outcome"] == "merged"
    commit_in(f.repo, {"fake_accept.py": "raise SystemExit(1)\n"} if why == "scenario"
              else {"add.py": "def add(a, b):\n    return a - b\n"}, "main is red")
    ask(f, "T-2")
    assert f.task("T-2")["status"] == "stuck" and not f.sent
    assert "T-2 is stuck" in f.told[-1] and "merged code" in f.told[-1]
    f.c.portal.call(lambda: f.c.app.state.flow.retry_review("demo", "T-2", by="lead"))  # as after a new code task
    assert f.task("T-2")["status"] == "review"


def test_the_code_waits_for_a_new_review_when_a_person_sent_the_tests_back(f):
    both_in_review(f)
    f.ok(f.post("/tasks/T-2/transition", {"to": "building", "note": "S2 is wrong"}))
    in_review_again(f, "T-2")  # done, without a new commit
    err = f.post("/tasks/T-1/merge-request").json()["error"]
    assert err["code"] == "ACCEPTANCE_PENDING" and not f.approvals("merge")
    review_again(f)
    assert gate_of(f)["task_id"] == "T-1"


def new_code_task(f, files, **scripts):
    """The tests of T-2 are red on the merged code, and a new code task of the item is built and reviewed for real, with
    automatic merge requests as in a real project."""
    good = (f.repo / "fake_accept.py").read_text()
    both_in_review(f, **scripts)
    assert merged(f, gate_of(f))["outcome"] == "merged"
    commit_in(f.repo, {"fake_accept.py": "raise SystemExit(1)\n"}, "main is red")
    f.c.app.state.flow.auto_merge_request = True
    ask(f, "T-2")
    assert f.task("T-2")["status"] == "stuck"
    f.script.on["backend-dev"] = builder({"fake_accept.py": good} | files)
    tid = f.ok(f.post("/tasks", {"title": "Fix the code", "item_id": "R-1", "role_id": "backend-dev"}), 201)["id"]
    f.ok(f.post(f"/tasks/{tid}/transition", {"to": "spec"}))
    f.ok(f.decide(open_gate(f.c.app, gate="spec", title="Fix the code", task_id=tid)["id"]))
    f.wait_task(tid, "ready")
    f.ok(f.post(f"/tasks/{tid}/assign"), 201)
    return tid


def gate_for(f, tid):
    return f.until(lambda: [a for a in f.approvals("merge") if a["task_id"] == tid], f"the merge gate of {tid}")[0]


def test_new_code_is_checked_with_the_red_tests_and_then_moshpit_asks_for_their_merge(f):
    tid = new_code_task(f, {"add.py": GOOD_ADD + "# fixed\n"})
    gate = gate_for(f, tid)
    assert gate["payload"]["tests_with"] == {"task": "T-2", "commit": f.git("rev-parse", "task/T-2")}
    f.c.portal.call(f.c.app.state.flow.acceptance_step, "demo")
    assert f.task("T-2")["status"] == "stuck"  # not before the new code is merged
    more = f.ok(f.post("/tasks", {"title": "More code", "item_id": "R-1", "role_id": "backend-dev"}), 201)["id"]
    assert merged(f, gate)["outcome"] == "merged"
    f.c.portal.call(f.c.app.state.flow.acceptance_step, "demo")
    assert f.task("T-2")["status"] == "stuck"  # not while other code of the item is open
    f.ok(f.post(f"/tasks/{more}/transition", {"to": "cancelled"}))
    f.c.portal.call(f.c.app.state.flow.acceptance_step, "demo")  # the dispatch pass
    assert merged(f, gate_for(f, "T-2"))["outcome"] == "merged"
    assert statuses(f) == ("done", "done") and not f.sent


def test_red_tests_are_not_asked_again_when_no_new_code_was_merged(f):
    tid = new_code_task(f, {"add.py": GOOD_ADD + "# fixed\n"})
    assert merged(f, gate_for(f, tid))["outcome"] == "merged"
    commit_in(f.repo, {"fake_accept.py": "raise SystemExit(1)\n"}, "main is red again")
    flow = f.c.app.state.flow
    f.c.portal.call(flow.acceptance_step, "demo")
    f.until(lambda: len([t for t in f.told if "T-2 is stuck" in t]) == 2, "T-2 is stuck again")
    retried = "SELECT 1 FROM audit_event WHERE action = 'review retried'"
    assert len(f.sql(retried)) == 1
    f.c.portal.call(flow.acceptance_step, "demo")
    assert len(f.sql(retried)) == 1 and f.task("T-2")["status"] == "stuck"


def test_red_tests_that_conflict_with_the_new_code_go_back(f):
    async def tester(client, text, tools):
        if text.startswith("Task"):
            folder = Path(client.options.cwd)
            (folder / OUTCOMES).parent.mkdir(parents=True)
            commit_in(folder, {OUTCOMES: json.dumps(PASSING), "helper.py": "# for the tests\n"})
            await tools.done("wrote the tests", [])

    async def reviewer(client, text, tools):
        await tools.review_report("approve", "ok", [{"severity": "nit", "file": "helper.py", "text": "used by tests"}]
                                  if "Review task T-2" in text else [])
    new_code_task(f, {"helper.py": "# for the code\n"}, tester=tester, reviewer=reviewer)
    f.until(lambda: f.sent, "T-2 is sent back")
    assert f.sent[0][0] == "T-2" and "conflicts in helper.py" in f.sent[0][1]
    assert f.task("T-2")["status"] == "building"


def test_a_test_task_that_conflicts_with_main_goes_back_to_merge_it(f):
    both_in_review(f)
    assert merged(f, gate_of(f))["outcome"] == "merged"
    spoil(f, "conflict")
    for n in range(3):  # its red merge checks do not use up its send-backs
        change(f, "INSERT INTO test_result (project_id, uid, task_id, kind, command, commit_sha, outcome, log_ref, ran_at)"
               " VALUES ('demo', ?, 'T-2', 'tests', '', '', 'fail', '', '')", f"red-{n}")
    ask(f, "T-2")
    assert f.task("T-2")["status"] == "building" and "git merge main" in f.sent[0][1]


def test_the_test_task_waits_for_new_code_when_the_code_was_cancelled(f):
    both_in_review(f)
    f.ok(f.post("/tasks/T-1/transition", {"to": "cancelled"}))
    err = f.post("/tasks/T-2/merge-request").json()["error"]
    assert err["code"] == "ACCEPTANCE_PENDING" and "new code task" in err["message"]
    with f.c.app.state.flow.conn() as c:
        [card] = [s for s in next_action.stalled(c, "demo", 0, {"T-2"}) if s["id"] == "T-2"]
    assert "new code task" in card["hint"]


@pytest.mark.parametrize("state", ["ready", "building", "review"])
def test_a_waive_cancels_the_open_test_task_and_what_runs_for_it(f, state):
    flow = f.c.app.state.flow
    if state == "review":
        both_in_review(f)
    else:
        async def never_done(client, text, tools):
            await asyncio.Event().wait()
        f.script.on["reviewer"], f.script.on["test-agent"] = approve_all, never_done
        f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD + "# built\n"})
        f.ok(f.decide(to_scenario_gate(f)["id"]))
        f.ok(f.post("/tasks/T-1/assign"), 201)
        reviewed(f, "T-1")
        if state == "building":
            f.ok(f.post("/tasks/T-2/assign"), 201)
            f.until(lambda: runs_of(f, "T-2"), "the test-agent runs")
    flow.queue_start("demo", "T-2", "builder_restart", "builder", {"prompt": "x", "agent_id": "nobody"})
    f.ok(waive(f, {"note": "no browser here"}), 201)
    assert f.task("T-2")["status"] == "cancelled" and f.task("T-1")["status"] == "review"
    assert not f.sql("SELECT 1 FROM start_queue WHERE task_id = 'T-2'")
    f.until(lambda: not runs_of(f, "T-2"), "its run is stopped")


def runs_of(f, tid):
    return [v for v in f.c.app.state.flow.get_mgr().live.values() if v.task_id == tid]


# the lead sends the tests back ---------------------------------------------------------------------

def lead_sends(f, reason="S2 asks for 4, its scenario says 3", tid="T-2"):
    return f.c.portal.call(f.c.app.state.flow.send_tests_back, "demo", tid, reason, "A-01")


def refusal(f, *args, **kw):
    with pytest.raises(GateError) as e:
        lead_sends(f, *args, **kw)
    return e.value.code


@pytest.mark.parametrize("state", ["in review", "red on the merged code"])
def test_the_lead_sends_wrong_tests_back_with_a_reason_in_the_audit_log(f, state):
    both_in_review(f)
    if state != "in review":
        assert merged(f, gate_of(f))["outcome"] == "merged"
        commit_in(f.repo, {"fake_accept.py": "raise SystemExit(1)\n"}, "main is red")
        ask(f, "T-2")
        assert f.task("T-2")["status"] == "stuck" and "moshpit_tests_send_back" in f.told[-1]
    assert "goes back" in lead_sends(f)
    assert f.task("T-2")["status"] == "building"
    assert "S2 asks for 4" in f.sent[-1][1] and "approved scenarios" in f.sent[-1][1]
    [row] = f.sql("SELECT actor_type, actor_id, detail FROM audit_event WHERE action = 'sent the acceptance tests back'")
    assert (row["actor_type"], row["actor_id"]) == ("agent", "A-01") and "S2 asks for 4" in row["detail"]


async def writes_once(client, text, tools):
    """The test-agent writes the tests; sent back, it calls done without a new commit."""
    if (Path(client.options.cwd) / OUTCOMES).exists():
        await tools.done("the tests are right", [])
    else:
        await writes_tests(PASSING)(client, text, tools)


@pytest.mark.parametrize("state", ["in review", "red on the merged code"])
def test_tests_the_lead_sent_back_need_a_new_review_even_without_a_new_commit(f, state):
    waits = []

    async def reviewer(client, text, tools):
        if "Review task T-2" in text:
            with f.c.app.state.flow.conn() as c:
                waits.append(acceptance.merge_wait(c, f.c.app.state.flow.project(c, "demo"), tasks.get(c, "demo", "T-1")))
        await tools.review_report("approve", "ok", [])
    both_in_review(f, reviewer=reviewer, tester=writes_once)
    if state != "in review":
        assert merged(f, gate_of(f))["outcome"] == "merged"
        commit_in(f.repo, {"fake_accept.py": "raise SystemExit(1)\n"}, "main is red")
        ask(f, "T-2")
    f.real = True
    lead_sends(f)
    f.until(lambda: len(f.sql("SELECT 1 FROM review WHERE task_id = 'T-2'")) == 2, "the new review of T-2")
    if state == "in review":
        assert "acceptance tests not written yet" in waits[1]  # the code waits for the new review


def test_code_that_wrong_tests_stopped_gets_its_gate_when_the_lead_does_what_the_answer_says(f):
    async def dev(client, text, tools):
        if text.startswith("Task"):
            file = Path(client.options.cwd) / "add.py"
            commit_in(client.options.cwd, {"add.py": (file.read_text() if f.sent else GOOD_ADD) + "# built\n"})
            await tools.done("built", [])

    async def tester(client, text, tools):
        if text.startswith("Task"):
            file = Path(client.options.cwd) / OUTCOMES
            fixed = file.exists()
            file.parent.mkdir(parents=True, exist_ok=True)
            commit_in(client.options.cwd, {OUTCOMES: json.dumps(PASSING if fixed else RED)})
            await tools.done("wrote the tests", [])
    f.real = f.c.app.state.flow.auto_merge_request = True
    both_in_review(f, dev=dev, tester=tester)
    # one wait for each round (a build, a review and a merge check), and a timeout says where it stood
    def seen():
        return statuses(f), len(f.sent), f.why_no_plan()

    for n in (1, 2):
        until(lambda: len(f.sent) >= n, f"send-back {n} of T-1", observe=seen)  # noqa: B023
    until(lambda: f.task("T-1")["status"] == "stuck", "T-1 stuck after the third failed check", observe=seen)
    assert [tid for tid, _ in f.sent] == ["T-1", "T-1"]
    f.until(lambda: "moshpit_tests_send_back" in (f.told or [""])[-1], "the lead is told")
    answer = lead_sends(f)
    assert "T-1 is stuck" in answer and "moshpit_retry_review" in answer
    f.c.portal.call(lambda: f.c.app.state.flow.retry_review("demo", "T-1", by="lead"))
    gate = gate_for(f, "T-1")
    assert gate["payload"]["tests_with"] == {"task": "T-2", "commit": f.git("rev-parse", "task/T-2")}
    assert len(f.sql("SELECT 1 FROM review WHERE task_id = 'T-2'")) == 2


def test_the_answer_does_not_name_code_that_is_stuck_for_another_reason(f):
    both_in_review(f)
    f.c.portal.call(f.c.app.state.flow.review_step_failed, "demo", "T-1", "REVIEW_ROUNDS", "too many rounds")
    assert "T-1" not in lead_sends(f)


def test_the_fourth_send_back_by_the_lead_goes_to_a_person(f):
    both_in_review(f, tester=writes_once)
    f.real = True
    for n in range(3):
        lead_sends(f)
        f.until(lambda: len(f.sql("SELECT 1 FROM review WHERE task_id = 'T-2'")) == n + 2, "the new review of T-2")  # noqa: B023
    assert "a person decides" in lead_sends(f)
    assert f.task("T-2")["status"] == "stuck" and len(f.sent) == 3
    assert refusal(f) == "TESTS_NOT_IN_REVIEW"


@pytest.mark.parametrize("why,code", [("no reason", "REASON_REQUIRED"), ("a code task", "NOT_THE_TEST_TASK"),
                                      ("not reviewed", "TESTS_NOT_IN_REVIEW"), ("a check runs", "MERGE_CHECK_RUNNING"),
                                      ("stuck for another reason", "TESTS_NOT_IN_REVIEW"), ("stopped", "STOPPED")])
def test_the_lead_cannot_send_back(f, why, code, monkeypatch):
    both_in_review(f)
    flow = f.c.app.state.flow
    if why == "not reviewed":
        commit_in(folder_of(f, "T-2"), {OUTCOMES: "{}"}, "after the review")
    if why == "a check runs":
        flow.checking[("demo", "T-2")] = "merge check"
    if why == "stuck for another reason":
        f.c.portal.call(flow.review_step_failed, "demo", "T-2", "REVIEW_ROUNDS", "too many rounds")
    if why == "stopped":
        monkeypatch.setattr(stops, "work_stopped_at", lambda *a: "2026-01-01T00:00:00Z")
    before = f.task("T-2")["status"]
    got = refusal(f, " " if why == "no reason" else "wrong", tid="T-1" if why == "a code task" else "T-2")
    assert got == (stops.STOPPED if code == "STOPPED" else code)
    assert f.task("T-2")["status"] == before and not f.sent


def test_only_the_lead_has_the_tool_and_it_passes_the_task_and_the_reason():
    assert "moshpit_tests_send_back" in tool_names(True, "lead")
    assert "moshpit_tests_send_back" not in tool_names(False, "test-agent")
    calls = []

    class Tools:
        team_findings = lead_findings = False

        async def tests_send_back(self, task_id, reason):
            calls.append((task_id, reason))
            return "ok"
    tool = {t.name: t for t in build_tools(Tools(), True, "lead")}["moshpit_tests_send_back"]
    asyncio.run(tool.handler({"task_id": "T-2", "reason": "wrong"}))
    assert calls == [("T-2", "wrong")]


def test_the_reviewer_judges_the_tests_against_the_scenarios_not_the_code(f):
    prompts = []

    async def reviewer(client, text, tools):
        prompts.append(text)
        await tools.review_report("approve", "ok", [])
    both_in_review(f, reviewer=reviewer)
    assert "never against the code" in prompts[1] and "never against the code" not in prompts[0]


def test_another_agent_is_refused_the_send_back(f):
    refused = []

    async def reviewer(client, text, tools):
        await tools.review_report("approve", "ok", [])
        try:
            await tools.tests_send_back("T-2", "wrong")
        except PermissionError as e:
            refused.append(str(e))
    both_in_review(f, reviewer=reviewer)
    f.until(lambda: len(refused) == 2, "both calls are refused")
    assert f.task("T-2")["status"] == "review" and not f.sent
