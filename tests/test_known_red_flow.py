"""An attached project with a red test on main: after a person accepted the list, its checks pass with that test red and
with no other, and the list only gets shorter. Real bubblewrap and kernel; no network."""

import shlex
import threading

import pytest

from moshpit import audit
from moshpit.flow import checks, first_tests, known_red
from tests.command_store import accept as accept_all
from tests.conftest import run_git
from tests.test_first_tests import (AID, JOIN_S, TESTS, UI, accept, code, env, name, pytestmark,  # noqa: F401
                                    shown)
from tests.waiting import until

RED = f"/v1/projects/{AID}/known-red"
KNOWN = "test_pay.Pay.test_sum"
BREAKS = TESTS.replace("    def test_rounds(self):\n        pass\n", "    def test_rounds(self):\n        self.fail()\n")
FIXED = TESTS.replace("self.assertEqual(1, 2)", "pass")


def start(env, code):
    name(env, code, test="python3 -m unittest")
    accept(env, "test")


def offered(env):
    return env.ok(env.c.get(RED, headers=UI))["offered"]


def yes(env, names):
    return env.c.post(RED, json={"names": names}, headers=UI)


def merged(env, code, branch, tests):
    """The merge check of a task branch whose test file is `tests`, as a merge request runs it."""
    run_git(code, "checkout", "-q", "-b", branch, "main")
    (code / "test_pay.py").write_text(tests)
    (code / f"{branch}.txt").write_text("x\n")
    run_git(code, "add", ".")
    run_git(code, "commit", "-q", "-m", branch)
    run_git(code, "checkout", "-q", "main")
    (code / ".worktrees" / branch).mkdir(parents=True, exist_ok=True)
    with env.c.app.state.flow.conn() as c:
        project = env.c.app.state.flow.project(c, AID)
        task = {"id": branch, "branch": branch, "worktree_path": str(code / ".worktrees" / branch)}
        run = checks.merge_commands(c, project, task | {"item_id": None, "role_id": None}, None)
    return checks.merged_with_main(project, task, **run, data_dir=env.c.app.state.runs.data_dir)


def test_without_a_persons_yes_a_red_test_fails_the_merge_check(env, code):
    start(env, code)
    assert offered(env) == [KNOWN]
    assert merged(env, code, "same", TESTS)["reason"] == "tests_fail"


def test_with_the_yes_the_same_red_test_passes_and_a_new_one_does_not(env, code):
    start(env, code)
    env.ok(yes(env, [KNOWN]))
    same = merged(env, code, "same", TESTS)
    assert (same["ok"], same["left_out"], same["left_out_whole"]) == (True, [KNOWN], True)
    assert merged(env, code, "breaks", BREAKS)["reason"] == "tests_fail"
    fixed = merged(env, code, "fixed", FIXED)
    assert (fixed["ok"], fixed["left_out"]) == (True, [])


def test_another_command_has_no_list(env, code):
    start(env, code)
    env.ok(yes(env, [KNOWN]))
    name(env, code, test="python3 -m unittest -v")
    accept(env, "test")
    assert env.ok(env.c.get(RED, headers=UI))["accepted"] is None  # the page says nothing is accepted
    assert merged(env, code, "same", TESTS)["reason"] == "tests_fail"


def test_another_setup_command_has_no_list(env, code):
    start(env, code)
    env.ok(yes(env, [KNOWN]))
    name(env, code, setup="python3 install.py", test="python3 -m unittest")
    accept(env, "setup")
    assert merged(env, code, "same", TESTS)["reason"] == "tests_fail"


def test_only_what_is_offered_can_be_accepted_and_only_by_a_person(env, code):
    start(env, code)
    assert yes(env, [KNOWN, "test_pay.Pay.test_rounds"]).status_code == 409
    assert env.c.post(RED, json={"names": [KNOWN]}).status_code == env.c.get(RED).status_code == 403
    assert env.ok(env.c.get(RED, headers=UI)) == {"offered": [KNOWN], "accepted": None}
    assert env.ok(yes(env, [KNOWN])) == {"offered": [], "accepted": [KNOWN]}


def test_the_list_gets_shorter_when_the_test_is_green_on_a_merge_and_never_longer(env, code):
    start(env, code)
    env.ok(yes(env, [KNOWN]))
    with env.c.app.state.flow.conn() as c:
        known_red.seen(c, AID, "merge:T-1", [KNOWN])
        known_red.merged(c, AID, "T-1")  # still red on the new main: it stays
        assert known_red.view(c, AID)["accepted"] == [KNOWN]
        known_red.seen(c, AID, "merge:T-2", [])
        known_red.merged(c, AID, "T-2")
        c.commit()
    assert env.ok(env.c.get(RED, headers=UI)) == {"offered": [], "accepted": []}  # the first run offers it no more
    assert yes(env, [KNOWN]).status_code == 409


@pytest.mark.parametrize("tests, outcome, left", [(TESTS, "pass", [KNOWN]), (BREAKS, "fail", None)],
                         ids=["as-before", "one-more"])
def test_the_task_check(env, code, tests, outcome, left):
    start(env, code)
    env.ok(yes(env, [KNOWN]))
    app = env.c.app.state
    with app.flow.conn() as c:
        project = app.flow.project(c, AID)
        cmd = checks.runnable(c, AID, "test")
        (code / "test_pay.py").write_text(tests)
        [out] = checks._run_cmds(c, app.bus, project, {"id": "T-1"}, app.runs.data_dir, [("tests", cmd)], code, "a" * 40,
                                 60)
        assert (out["outcome"], out["exit_code"], out.get("left_out")) == (outcome, 1, left)
        assert known_red.of_results(c, AID).get(out["uid"]) == left
        said = [r[0] for r in c.execute("SELECT action FROM audit_event WHERE action LIKE '%left out'")]
        assert said == (["tests passed, 1 red test accepted before left out"] if left else [])
        assert shlex.split(c.execute("SELECT command FROM test_result").fetchone()[0]) == cmd


def test_a_run_going_when_the_first_task_starts_does_not_write_over_the_stored_one(env, code):
    name(env, code, test="python3 says.py old 0")
    accept(env, "test")
    name(env, code, test="python3 waits.py")
    app, out = env.c.app.state, []
    with app.flow.conn() as c:
        accept_all(c, AID)
    run = threading.Thread(target=lambda: out.append(first_tests.run(app.db_path, app.bus, app.runs.data_dir, AID)))
    run.start()
    started = until(lambda: next(iter((code / ".worktrees").glob("_first-*/started")), None), "the test command runs")
    with app.flow.conn() as c:  # the row a task start writes
        audit.record(c, AID, "changed task status", "task", "T-1", {"from": "ready", "to": "building"},
                     actor_type="moshpit", actor_id="moshpit")
        c.commit()
    (started.parent / "go").write_text("")
    run.join(JOIN_S)
    assert not run.is_alive() and out == [None] and shown(env)["command"] == "python3 says.py old 0"
