"""A merge that the end of the server cuts off before its gate is there goes on at the next start, and an older merge
gate stays until the new one is there. On the real app with scripted agents and real git. What else goes on at a start:
test_yes_after_restart.py and test_task_after_restart.py."""

import asyncio
import contextlib
import sqlite3

import pytest

from moshpit import stops
from moshpit.flow import checks, reviewed
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from tests.flow_env import GOOD_ADD, PLAN, commit_in, make_api
from tests.test_acceptance import RUNNER, S1, S2, approve_all, scenario_gates, writes_tests
from tests.test_flow import build_flow  # noqa: F401  (a fixture)
from tests.test_approval_round import Round, merge_gates


def snapshot(path, to):
    """The database as it is now. Put back later, it is what a crash at this moment leaves: nothing of the server's
    end is stored."""
    with contextlib.closing(sqlite3.connect(path)) as c, contextlib.closing(sqlite3.connect(to)) as copy:
        c.backup(copy)


@pytest.mark.parametrize("at", ["approved", "merge check", "new gate"])
@pytest.mark.parametrize("older_gate", [False, True], ids=["no gate before", "an older gate"])
def test_a_crash_between_the_approval_and_the_gate_leaves_no_task_without_one(tmp_path, repo, monkeypatch, build_api, older_gate, at):
    client, f = build_api()
    crash = tmp_path / "crash.db"
    with client:
        r = Round(f)
        path = client.app.state.db_path

        def crash_in(module, name):
            real = getattr(module, name)

            def noted(*a, **kw):
                out = real(*a, **kw) if name == "approved" else None
                if (out or name != "approved") and not crash.exists():
                    snapshot(path, crash)
                return real(*a, **kw) if out is None else out
            monkeypatch.setattr(module, name, noted)

        if older_gate:
            r.gate()
            r.commit("late")
        crash_in(*{"approved": (reviewed, "approved"), "merge check": (checks, "merged_with_main"),
                   "new gate": (approvals, "raise_gate")}[at])
        if older_gate:
            assert f.post(f"/tasks/{r.tid}/merge-request").status_code == 409
        else:
            r.waive()
        r.open_gate()
        r.idle()
        assert len(merge_gates(f)) == 1 + older_gate
    snapshot(crash, path)
    with contextlib.closing(sqlite3.connect(path)) as c:  # nothing is closed before the new gate is there
        assert [s for s, in c.execute("SELECT status FROM approval WHERE gate = 'merge'")] == ["open"] * older_gate
    with r.next_server(make_api(tmp_path, repo, monkeypatch, existing_project=True, auto_merge_request=True)):
        r.open_gate()
        r.idle()
        assert sorted(s for s, _ in merge_gates(r.f)) == ["open"] + ["withdrawn"] * older_gate
        assert len(r.reviews()) == 1


def test_a_start_asks_for_no_merge_again_that_somebody_has_answered(build_flow, monkeypatch):  # noqa: F811
    """A gate that a person took back, and a merge that was refused and waits for a retry on its card."""
    r = Round(build_flow)
    flow = r.f.c.app.state.flow
    r.auto(True)

    def start_again():
        r.f.c.portal.call(flow._after_boot)
        r.idle()
        r.f.c.portal.call(asyncio.sleep, 0.3)

    first = r.gate()
    start_again()
    assert [s for s, _ in merge_gates(r.f)] == ["open"]
    r.f.ok(r.f.decide(first["id"], "withdraw"))
    start_again()
    assert [s for s, _ in merge_gates(r.f)] == ["withdrawn"]
    second = r.gate()
    (r.f.repo / "add.py").write_text("in the way")
    assert r.decide(second, "human") == "MERGE_BLOCKED"
    start_again()
    assert sorted(s for s, _ in merge_gates(r.f)) == ["approved", "withdrawn"]
    monkeypatch.setattr(checks, "merged_with_main", lambda *a, **kw: {"ok": False, "reason": "error"})
    assert r.f.post(f"/tasks/{r.tid}/merge-request").status_code == 409  # a new request fails: the card keeps its retry
    assert sorted(s for s, _ in merge_gates(r.f)) == ["approved", "withdrawn"]


def pause(r):
    r.f.ok(r.f.post("/build/dispatcher/pause", {"reason": "hold on"}))


def resume(r):
    r.f.ok(r.f.post("/build/dispatcher/resume", {"reason": "go on"}))


def kept(r):
    """Nothing is asked, and the merge request is kept for the end of the hold."""
    flow = r.f.c.app.state.flow
    r.f.until(lambda: not flow.background and r.f.sql("SELECT 1 FROM held_step WHERE step = '_auto_merge_request'"),
              "the kept merge request")
    assert merge_gates(r.f) == []


@pytest.mark.parametrize("hold", ["paused", "task stopped", "killed"])
def test_a_start_in_a_held_project_asks_for_the_left_merge_after_the_hold(build_flow, hold):  # noqa: F811
    r = Round(build_flow)  # approved while merges were not asked by themselves: a merge is left to ask
    flow = r.f.c.app.state.flow

    r.commit("late")  # no check ran on it: the merge request runs the checks first, and only once
    ran = len(r.actions("ran tests"))

    def work(change):
        with flow.conn() as c:
            change(c, "demo", r.tid)
            c.commit()

    if hold == "paused":
        pause(r)
    elif hold == "task stopped":
        work(stops.stop_work)
    else:
        r.f.ok(r.f.c.post("/v1/stop-all"))
    r.f.c.portal.call(flow._after_boot)
    kept(r)
    if hold == "paused":
        resume(r)
    elif hold == "task stopped":
        work(stops.lift_work)
        flow.replay_held()  # as when a person's run of that work is up
    else:
        r.f.post("/lead")  # the person starts the lead: the stop is lifted
    r.open_gate()
    r.f.until(lambda: not flow.background, "what the end of the hold started to end")
    assert len(r.actions("ran tests")) == ran + 1


def test_a_review_step_of_an_approved_task_keeps_its_merge_request_in_a_pause(build_flow):  # noqa: F811
    r = Round(build_flow)
    flow = r.f.c.app.state.flow
    pause(r)
    r.f.c.portal.call(flow._check_and_review, "demo", r.tid)
    kept(r)
    resume(r)
    r.open_gate()


def test_a_pause_before_the_checks_of_a_new_commit_keeps_them_from_running(build_flow, monkeypatch):  # noqa: F811
    r = Round(build_flow)
    flow = r.f.c.app.state.flow
    r.commit("late")  # no check ran on it, so the merge request runs the checks first
    ran = len(r.actions("ran tests"))

    async def pause_and_say_no_run_is_left(pid, tid):
        flow.dispatcher.pause(pid, "human", "hold on")
        return False
    monkeypatch.setattr(flow, "_run_left", pause_and_say_no_run_is_left)

    with pytest.raises(GateError) as refusal:
        r.f.c.portal.call(flow._auto_merge_request, "demo", r.tid)
    assert refusal.value.code == stops.HELD
    assert len(r.actions("ran tests")) == ran and merge_gates(r.f) == []


def test_the_pass_that_asks_for_approved_tests_keeps_its_request_in_a_pause(build_api, repo):
    client, f = build_api(acceptance=True, acceptance_command="python3 fake_accept.py {item} {results} {evidence}")
    with client:
        commit_in(repo, {"fake_accept.py": RUNNER, "add.py": GOOD_ADD}, "runner")
        flow = f.c.app.state.flow
        flow.auto_merge_request = False  # the approved tests wait for the pass

        async def po(client, text, tools):
            await tools.scenarios_write("R-1", [S1, S2], None)
        f.script.on.update({"po-agent": po, "reviewer": approve_all, "test-agent": writes_tests({"S1": "pass", "S2": "pass"})})
        f.plan_and_approve_specs(PLAN)
        f.ok(f.decide(f.until(lambda: scenario_gates(f), "the scenarios gate")[0]["id"]))
        f.ok(f.post("/tasks/T-2/assign"), 201)
        f.wait_task("T-2", "review")
        f.until(lambda: f.get("/tasks/T-2/checks").json()["reviews"] and not flow.background, "the review of the tests")

        flow.auto_merge_request = True
        f.ok(f.post("/build/dispatcher/pause", {"reason": "hold on"}))
        with flow.conn() as c:  # the code of the item is merged: the approved tests may merge now
            c.execute("UPDATE task SET status = 'done' WHERE id = 'T-1'")
            c.commit()
        f.c.portal.call(flow.acceptance_step, "demo")
        f.until(lambda: not flow.background and f.sql("SELECT 1 FROM held_step WHERE step = '_auto_merge_request'"),
                "the kept merge request")
        assert not f.approvals("merge")
        f.ok(f.post("/build/dispatcher/resume", {"reason": "go on"}))
        f.until(lambda: [a["task_id"] for a in f.approvals("merge")] == ["T-2"], "the merge gate of the tests")
