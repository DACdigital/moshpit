"""What the lead is told it can do about a stuck task (flow/stuck_hold.py)."""

import json

import pytest

from moshpit import stops

from moshpit.flow import checks, forge_flow, retry

from moshpit.gates.errors import GateError

from tests.flow_env import commit_in

from tests.scenario_change_env import order, question

from tests.test_acceptance_earlier import two_items  # noqa: F401 - the fixture


from tests.test_stuck_hold import (  # noqa: F401 - the fixtures
    BOTH,
    OWNS,
    adds_a_line,
    both,
    held_setup,
    hold,
    order_item,
    refusal,
    release,
    same,
    set_task,
    status,
    stick,
    stuck,
)



def says(f, tid="T-3"):
    from moshpit.flow import stuck_hold  # here: an import at the top would fail every test of this file on the old code

    with f.c.app.state.flow.conn() as c:
        return stuck_hold.instead(c, f.c.app.state.flow.project(c, "demo"), tid,
                                  running=tid in f.c.app.state.runs.active_task_ids("demo"))


@BOTH
@pytest.mark.parametrize("state, said, never", [
    ("done", "nothing to start", "person"),
    ("review", "nothing to start", "person"),
    ("cancelled", "nothing to start", "person"),
    ("review step", "moshpit_retry_review", "person"),
    ("sent back too often", "a person decides", "moshpit_retry_review"),
    ("retries used up", "a person decides", "moshpit_retry_review"),
    ("work stopped", "a person decides", "moshpit_retry_review"),
    ("no command", "a person decides", "moshpit_retry_review"),
    ("open approval", "AP-", "moshpit_retry_review"),
    ("running", "still works on it", "person"),
    ("set aside", "a person decides", "moshpit_retry_review"),
])
def test_what_the_refusal_says_fits_the_state_of_the_task(held_setup, monkeypatch, state, said, never):
    f = held_setup
    flow, mgr = f.c.app.state.flow, f.c.app.state.runs
    if state in ("done", "review", "cancelled"):
        set_task(f, "T-3", status=state)
    elif state == "running":
        set_task(f, "T-3", status="building")
        live = mgr.active_task_ids
        monkeypatch.setattr(mgr, "active_task_ids", lambda pid: live(pid) | {"T-3"})
    elif state == "set aside":
        stick(f, "T-3", "api", "human")
    else:
        stick(f, "T-3", retry.PERSON_VIA if state == "sent back too often" else retry.VIA)
    if state == "retries used up":
        monkeypatch.setattr(retry, "lead_retries", lambda c, pid, tid: retry.LEAD_CAP)
    if state == "work stopped":
        monkeypatch.setattr(stops, "work_stopped_at", lambda c, pid, tid: {"at": "now"})
    if state == "no command":
        def refuse(*a):
            raise GateError(409, "NO_TEST_COMMAND", "no test command")
        monkeypatch.setattr(checks, "commands_for", refuse)
    if state == "open approval":
        with flow.conn() as c:
            flow._raise_gate(c, "demo", "question", "Which?", agent_id="A-05", task_id="T-3",
                             payload={"question": "Which?"})
            c.commit()
        set_task(f, "T-3", status="building")
    text = says(f)
    assert said in text and never not in text, text


def step(f):
    from moshpit.flow import stuck_hold  # here: see `says`

    with f.c.app.state.flow.conn() as c:
        return stuck_hold.next_step(c, f.c.app.state.flow.project(c, "demo"), "T-1", "T-3")


@BOTH
@pytest.mark.parametrize("why", ["not a builder", "merges on GitHub", "has a pull request", "project gets pull requests",
                                 "no open test task", "own item", "scenarios not approved"])
def test_no_next_step_when_an_order_cannot_do_it(held_setup, repo, monkeypatch, why):
    f = held_setup
    stick(f, "T-3", retry.VIA)
    assert "moshpit_scenario_change" in step(f)
    if why == "not a builder":
        set_task(f, "T-1", role_id="test-agent")
    elif why == "merges on GitHub":
        set_task(f, "T-1", merges_on_github=1)
    elif why == "has a pull request":
        set_task(f, "T-1", pr_number=5)
    elif why == "project gets pull requests":
        monkeypatch.setattr(forge_flow, "gets_pr", lambda c, p: True)
    elif why == "no open test task":
        set_task(f, "T-2", status="cancelled")
    elif why == "own item":
        (repo / "tests/acceptance/R-1").mkdir(parents=True, exist_ok=True)
        commit_in(repo, {"tests/acceptance/R-1/test_own.py": "x = 1\n"}, "R-1 on main")
        set_task(f, "T-3", owns=json.dumps(["tests/acceptance/R-1/test_own.py"]))
    else:
        with f.c.app.state.flow.conn() as c:
            c.execute("UPDATE scenario_set SET status = 'skipped' WHERE item_id = 'R-5'")
            c.commit()
    assert step(f) == ""


@BOTH
def test_the_next_step_leaves_out_what_a_waiting_order_names(held_setup):
    f = held_setup
    stick(f, "T-3", retry.VIA)
    f.aid = question(f)
    order(f, item="R-0", scenarios=same(f, "R-0"), source=f.aid)  # a person is still to decide it
    assert "R-5" in step(f) and "R-0" not in step(f)


@BOTH
@pytest.mark.parametrize("state, said", [("ready", "not stuck"), ("setup waits", "a person decides")])
def test_the_refusal_names_no_step_that_would_be_refused(held_setup, monkeypatch, state, said):
    f = held_setup
    if state == "ready":
        set_task(f, "T-3", status="ready")
    else:
        stick(f, "T-3", retry.VIA)

        real = checks.runnable

        def refuse(c, pid, name):
            if name == "setup":
                raise GateError(409, "COMMAND_NOT_ACCEPTED", "the setup command waits")
            return real(c, pid, name)
        monkeypatch.setattr(checks, "runnable", refuse)
    assert said in says(f)


@BOTH
def test_the_refused_restart_of_a_task_with_a_live_run_says_so(held_setup, monkeypatch):
    f = held_setup
    set_task(f, "T-3", status="building")
    mgr = f.c.app.state.runs
    live = mgr.active_task_ids
    monkeypatch.setattr(mgr, "active_task_ids", lambda pid: live(pid) | {"T-3"})
    assert "still works on it" in refusal(f)
