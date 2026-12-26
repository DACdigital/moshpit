"""The code task is judged together with the reviewed branch of the item's test task: the code merges first, the
tests after it. Real git, real merge check; the acceptance command of test_acceptance stands in for the test run."""

import json
from pathlib import Path

import pytest

from moshpit.flow import merge
from tests.flow_env import GOOD_ADD, builder, commit_in
from tests.test_acceptance_giveup import waive
from tests.test_acceptance import acc, approve_all, to_scenario_gate, writes_tests  # noqa: F401 - acc is a fixture

OUTCOMES = "tests/acceptance/R-1/outcomes.json"
PASSING = {"S1": "pass", "S2": "pass"}


def reviewed(f, tid):
    f.wait_task(tid, "review")
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], f"review of {tid}")


def both_in_review(f, outcomes=PASSING, reviewer=approve_all, tester=None, dev=None):
    """Builder T-1 and test task T-2 both in review and reviewed; nothing merged."""
    f.script.on["reviewer"] = reviewer
    f.script.on["backend-dev"] = dev or builder({"add.py": GOOD_ADD + "# built\n"})
    f.script.on["test-agent"] = tester or writes_tests(outcomes)
    f.ok(f.decide(to_scenario_gate(f)["id"]))
    f.ok(f.post("/tasks/T-1/assign"), 201)
    reviewed(f, "T-1")
    f.ok(f.post("/tasks/T-2/assign"), 201)
    reviewed(f, "T-2")


def ask(f, tid="T-1"):
    return f.post(f"/tasks/{tid}/merge-request")


def gate_of(f, tid="T-1"):
    return f.ok(ask(f, tid), 201)["approval"]


def merged(f, gate):
    return f.ok(f.decide(gate["id"]))["effects"]["merge"]


def folder_of(f, tid):
    return f.sql("SELECT worktree_path FROM task WHERE id = ?", tid)[0]["worktree_path"]


def test_the_code_merges_first_after_a_check_with_the_reviewed_tests(acc):
    f = acc
    both_in_review(f)
    tests_commit = f.git("rev-parse", "task/T-2")
    gate = gate_of(f)
    assert gate["payload"]["tests_with"] == {"task": "T-2", "commit": tests_commit}
    assert f.get("/acceptance/items/R-1").json()["totals"]["pass"] == 2
    assert merged(f, gate)["outcome"] == "merged"
    assert "# built" in (f.repo / "add.py").read_text() and not (f.repo / OUTCOMES).exists()
    assert merged(f, gate_of(f, "T-2"))["outcome"] == "merged"
    assert (f.repo / OUTCOMES).exists()


def test_a_scenario_that_fails_with_the_unmerged_tests_stops_the_code_task(acc):
    f = acc
    both_in_review(f, {"S1": "pass", "S2": "fail"})
    err = ask(f).json()["error"]
    assert err["code"] == "MERGE_CHECK" and "S2: expected 3, got 1" in err["message"]
    assert "do not merge task/T-2" in err["message"]
    assert not f.approvals("merge")


@pytest.mark.parametrize("why", ["changes asked", "commit after the review"])
def test_tests_without_an_approving_review_of_their_commit_are_waited_for(acc, why):
    f = acc

    async def reviewer(client, text, tools):
        no = why == "changes asked" and "Review task T-2" in text
        await tools.review_report("changes" if no else "approve", "x",
                                  [{"severity": "blocking", "file": OUTCOMES, "text": "weak"}] if no else [])
    async def stays(pid, tid, text):  # as a task that is in review again after the verdict
        pass
    f.c.app.state.flow._send_back = stays
    both_in_review(f, reviewer=reviewer)
    if why != "changes asked":
        commit_in(folder_of(f, "T-2"), {OUTCOMES: json.dumps({"S1": "pass"})}, "more")
    err = ask(f).json()["error"]
    assert err["code"] == "ACCEPTANCE_PENDING" and "T-2" in err["message"]


@pytest.mark.parametrize("change", ["new commit", "sent back", "sent back and waived"])
def test_tests_that_change_while_the_gate_is_open_stop_the_merge(acc, change):
    f = acc
    both_in_review(f)
    gate = gate_of(f)
    if change == "new commit":
        commit_in(folder_of(f, "T-2"), {OUTCOMES: json.dumps({"S1": "fail"})}, "more")
    else:
        with f.c.app.state.flow.conn() as c:
            c.execute("UPDATE task SET status = 'building' WHERE id = 'T-2'")
            c.commit()
    main = f.git("rev-parse", "main")
    if change == "sent back and waived":  # the tests no longer count
        f.ok(waive(f))
        assert merged(f, gate)["outcome"] == "merged"
        return
    out = merged(f, gate)
    assert out["outcome"] == "failed" and out["code"] == "TESTS_CHANGED"
    assert f.git("rev-parse", "main") == main and f.task("T-1")["status"] == "review"
    if change == "sent back":  # its old approval does not count while it is being built
        assert ask(f).json()["error"]["code"] == "ACCEPTANCE_PENDING"


@pytest.mark.parametrize("then", ["same", "changed"])
def test_tests_merged_while_the_gate_is_open_must_be_the_checked_ones(acc, then):
    f = acc
    both_in_review(f)
    gate = gate_of(f)
    assert merged(f, gate_of(f, "T-2"))["outcome"] == "merged"
    if then == "changed":
        commit_in(f.repo, {OUTCOMES: "{}"}, "other tests")
    out = merged(f, gate)
    assert out["outcome"] == "merged" if then == "same" else out["code"] == "TESTS_CHANGED"


def test_a_gate_raised_again_still_names_the_tests_and_the_steering_files(acc):
    f = acc
    both_in_review(f)
    gate = gate_of(f)
    commit_in(folder_of(f, "T-1"), {"conftest.py": "# late\n"}, "more")
    assert merged(f, gate)["code"] == "BRANCH_MOVED"
    again = f.until(lambda: f.approvals("merge"), "the new merge card")[0]["payload"]  # raised after the checks
    assert again["tests_with"] == gate["payload"]["tests_with"] and again["test_setup"] == ["conftest.py"]


@pytest.mark.parametrize("files", [{OUTCOMES: "{}"}, None], ids=["conflict", "no tests in the branch"])
def test_a_test_branch_that_cannot_be_checked_is_waited_for_not_sent_back(acc, files):
    f = acc

    async def writes_nothing(client, text, tools):  # reviewed all the same: the branch ends with no test
        if text.startswith("Task"):
            commit_in(client.options.cwd, {"notes.txt": "x"})
            f.git("-C", str(client.options.cwd), "rm", "-q", "notes.txt")
            f.git("-C", str(client.options.cwd), "commit", "-q", "-m", "no tests")
            await tools.done("nothing", [])
    both_in_review(f, tester=None if files else writes_nothing)
    if files:  # main got another file at the same path
        (f.repo / OUTCOMES).parent.mkdir(parents=True)
        commit_in(f.repo, files, "other")
    err = ask(f).json()["error"]
    assert err["code"] == "ACCEPTANCE_PENDING" and "T-2" in err["message"]
    assert f.task("T-1")["status"] == "review"


@pytest.mark.parametrize("case", ["reviewed code", "code changed since its review", "code without an approval"])
def test_the_approving_review_of_the_tests_asks_for_the_waiting_merge(acc, case):
    f = acc
    f.c.app.state.flow.auto_merge_request = True
    asked = []

    async def fake(pid, tid):
        asked.append(tid)

    async def reviewer(client, text, tools):
        if "Review task T-2" in text and case == "code changed since its review":
            commit_in(folder_of(f, "T-1"), {"add.py": GOOD_ADD}, "more")  # its approval counts for this commit too
        if "Review task T-2" in text and case == "code without an approval":
            with f.c.app.state.flow.conn() as c:
                c.execute("DELETE FROM review WHERE task_id = 'T-1'")
                c.commit()
        await tools.review_report("approve", "ok", [])
    f.c.app.state.flow._auto_merge_request = fake
    both_in_review(f, reviewer=reviewer)
    times = 1 if case == "code without an approval" else 2  # after its own review, and after the review of the tests
    f.until(lambda: "T-2" in asked and asked.count("T-1") >= times, "asked")
    assert asked.count("T-1") == times


def test_files_that_steer_the_test_run_are_named_to_the_reviewer_and_on_the_card(acc):
    f = acc
    prompts = []

    async def reviewer(client, text, tools):
        prompts.append(text)
        await tools.review_report("approve", "ok", [])
    setup = {"conftest.py": "# root\n", "tests/conftest.py": "# tests\n", "pytest.ini": "[pytest]\n",
             "docs/conftest.py": "# not on the way to the tests\n"}
    original = f.post

    def post(path, *args, **kw):  # the plan of this case has no owns list
        if path == "/tasks/T-1/assign":
            with f.c.app.state.flow.conn() as c:
                c.execute("UPDATE task SET owns = '[]' WHERE id = 'T-1'")
                c.commit()
        return original(path, *args, **kw)
    f.post = post
    async def dev(client, text, tools):
        if text.startswith("Task"):
            for name in setup:
                (Path(client.options.cwd) / name).parent.mkdir(exist_ok=True)
            commit_in(client.options.cwd, {"add.py": GOOD_ADD + "# built\n", **setup})
            await tools.done("implemented", [])
    both_in_review(f, reviewer=reviewer, dev=dev)
    named = ["conftest.py", "pytest.ini", "tests/conftest.py"]
    assert f"from outside tests/acceptance: {', '.join(named)}." in prompts[0]
    gate = gate_of(f)
    assert gate["payload"]["test_setup"] == named and "outside_owns" not in gate["payload"]
    assert "3 file(s) that steer the test run" in gate["title"]


@pytest.mark.parametrize("chain", [["handoff_from"], ["resumed_from"], ["handoff_from", "resumed_from"]],
                         ids=["handoff", "resume", "handoff then resume"])
def test_an_approval_from_a_continued_reviewer_run_counts(acc, chain):
    f = acc
    both_in_review(f)
    run = f.sql("SELECT run_id FROM review WHERE task_id = 'T-2'")[0]["run_id"]
    with f.c.app.state.flow.conn() as c:  # the reviewer went on in a new run, which reported the verdict
        for n, column in enumerate(chain):
            c.execute("CREATE TEMP TABLE later AS SELECT * FROM run WHERE id = ?", (run,))
            new = f"run-later-{n}"
            c.execute(f"UPDATE later SET id = ?, uid = ?, handoff_from = NULL, resumed_from = NULL, {column} = ?",
                      (new, new, run))
            c.execute("INSERT INTO run SELECT * FROM later")
            c.execute("DROP TABLE later")
            run = new
        c.execute("UPDATE review SET run_id = ? WHERE task_id = 'T-2'", (run,))
        c.commit()
    assert gate_of(f)["payload"]["tests_with"]["task"] == "T-2"


@pytest.mark.parametrize("auto", [True, False], ids=["asks by itself", "a person asks"])
def test_after_changed_tests_the_merge_is_asked_for_again(acc, auto):
    f = acc
    flow = f.c.app.state.flow
    both_in_review(f)
    old = gate_of(f)
    commit_in(folder_of(f, "T-2"), {OUTCOMES: json.dumps({"S1": "pass", "S2": "pass", "S3": "pass"})}, "more tests")
    new = f.git("rev-parse", "task/T-2")
    f.c.portal.call(flow.start_review, "demo", "T-2")
    f.until(lambda: len(f.sql("SELECT 1 FROM review WHERE task_id = 'T-2'")) == 2, "second review of T-2")
    flow.auto_merge_request = auto
    assert merged(f, old)["code"] == "TESTS_CHANGED"
    if auto:
        gate = f.until(lambda: f.approvals("merge"), "the gate with the new tests")[0]
        assert gate["payload"]["tests_with"]["commit"] == new and merged(f, gate)["outcome"] == "merged"
    else:
        assert not f.approvals("merge")


def test_a_test_task_sent_back_during_the_request_is_waited_for(acc, monkeypatch):
    f = acc
    both_in_review(f)
    scan = merge.refuse_credentials

    def sent_back_meanwhile(*args, **kw):
        with f.c.app.state.flow.conn() as c:
            c.execute("UPDATE task SET status = 'building' WHERE id = 'T-2'")
            c.commit()
        return scan(*args, **kw)
    monkeypatch.setattr(merge, "refuse_credentials", sent_back_meanwhile)  # between the two looks at the test task
    err = ask(f).json()["error"]
    assert err["code"] == "ACCEPTANCE_PENDING" and "T-2" in err["message"]
    assert f.task("T-1")["status"] == "review" and not f.approvals("merge")


def test_the_card_names_the_files_the_test_branch_changes_outside_the_tests(acc):
    f = acc

    async def reviewer(client, text, tools):
        await tools.review_report("approve", "ok", [{"severity": "nit", "file": "helper.py", "text": "used by tests"}]
                                  if "Review task T-2" in text else [])

    async def tester(client, text, tools):
        if text.startswith("Task"):
            d = Path(client.options.cwd) / "tests/acceptance/R-1"
            d.mkdir(parents=True)
            commit_in(client.options.cwd, {OUTCOMES: json.dumps(PASSING), "helper.py": "# for the tests\n"})
            await tools.done("wrote the tests", [])
    both_in_review(f, reviewer=reviewer, tester=tester)
    gate = gate_of(f)
    assert gate["payload"]["tests_outside"] == ["helper.py"]
    commit_in(folder_of(f, "T-1"), {"add.py": GOOD_ADD + "# more\n"}, "more")
    assert merged(f, gate)["code"] == "BRANCH_MOVED"
    again = f.until(lambda: f.approvals("merge"), "the new merge card")[0]["payload"]  # raised after the checks
    assert again["tests_outside"] == ["helper.py"]


def test_tests_merged_during_the_request_are_checked_on_the_new_main(acc, monkeypatch):
    f = acc
    both_in_review(f)
    scan, done = merge.refuse_credentials, []

    def merged_meanwhile(*args, **kw):
        if not done:
            done.append(f.git("merge", "-q", "--no-ff", "--no-edit", "task/T-2"))
            with f.c.app.state.flow.conn() as c:
                c.execute("UPDATE task SET status = 'done' WHERE id = 'T-2'")
                c.commit()
        return scan(*args, **kw)
    monkeypatch.setattr(merge, "refuse_credentials", merged_meanwhile)  # after main was read for the check
    gate = gate_of(f)
    assert gate["payload"]["main_head"] == f.git("rev-parse", "main") and "tests_with" not in gate["payload"]
    assert f.task("T-1")["status"] == "review"


def test_a_scenario_without_a_test_waits_for_the_test_task(acc):
    f = acc
    both_in_review(f, {"S1": "pass"})
    err = ask(f).json()["error"]
    assert err["code"] == "ACCEPTANCE_PENDING" and "T-2 did not check every scenario" in err["message"]
    assert f.task("T-1")["status"] == "review" and not f.approvals("merge")
