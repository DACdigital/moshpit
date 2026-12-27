"""A merge that was approved but did not run is asked for again at the next start of the server, and a task that waits
for something else is left alone."""

import asyncio
import concurrent.futures
import contextlib
import sqlite3
import threading

import pytest

from moshpit import db, stops
from moshpit.flow import acceptance, checks, merge
from tests.flow_env import make_api
from tests.test_flow import build_flow  # noqa: F401  (a fixture)
from tests.test_approval_round import Round, merge_gates
from tests.test_merge_after_restart import snapshot


@pytest.mark.parametrize("late", [False, True], ids=["same commit", "a commit while no server ran"])
def test_a_crash_between_the_yes_and_the_merge_asks_again(tmp_path, repo, monkeypatch, build_api, late):
    """Nothing is merged on the old yes, and a newer commit is checked first."""
    client, f = build_api()
    with client:
        r = Round(f)
        path, gate = client.app.state.db_path, r.gate()

        def ends(*a, **kw):
            snapshot(path, tmp_path / "crash.db")
            raise merge.GateError(409, "MERGE_BLOCKED", "this server does not get to it")

        with monkeypatch.context() as m:
            m.setattr(merge, "merge_task", ends)
            assert r.decide(gate, "human") == "MERGE_BLOCKED"
        r.idle()
    snapshot(tmp_path / "crash.db", path)
    if late:
        r.commit("late")
    with r.next_server(make_api(tmp_path, repo, monkeypatch, existing_project=True, auto_merge_request=True)):
        new = r.open_gate()
        assert new["id"] != gate["id"] and r.on_main() is None and len(r.reviews()) == 1
        assert r.decide(new, "human") is None
        r.f.wait_task(r.tid, "done")
        assert r.on_main() == ("# late" if late else "# built 1")


@pytest.mark.parametrize("why", ["project stopped", "task stopped", "scenarios are pending", "a person asks", "changes asked for",
                                 "a gate from before another review"])
def test_a_start_leaves_a_task_alone_that_waits_for_something_else(build_flow, monkeypatch, why):  # noqa: F811
    r = Round(build_flow)
    flow, asked = r.f.c.app.state.flow, []

    async def ask(pid, tid):
        asked.append(tid)

    flow._auto_merge_request = ask
    r.f.c.portal.call(flow._ask_left_merges)  # what a start calls
    r.f.until(lambda: asked == [r.tid], "it is asked for when nothing is in the way")
    with db.connect(r.f.c.app.state.db_path) as c:
        if why == "project stopped":
            stops.stop(c, "demo", stops.PROJECT)
        elif why == "task stopped":
            stops.stop_work(c, "demo", r.tid)
        elif why == "changes asked for":
            c.execute("UPDATE review SET verdict = 'changes'")
        c.commit()
    if why == "scenarios are pending":
        monkeypatch.setattr(acceptance, "merge_wait", lambda *a: "not approved yet")
    elif why == "a gate from before another review":
        r.gate()
        r.f.ok(r.f.post(f"/tasks/{r.tid}/review/start"), 201)
        r.f.until(lambda: len(asked) == 2, "the second approval of the same commit")
        r.idle()
        asked.pop()
    r.auto(why != "a person asks")
    r.f.c.portal.call(flow._ask_left_merges)
    r.f.c.portal.call(asyncio.sleep, 0.1)
    assert asked == [r.tid]


@pytest.mark.parametrize("by, again", [("human", "a stop is lifted"), ("lead", "a stop is lifted"), ("human", "a person asks")])
def test_a_merge_that_ends_while_it_is_asked_for_again_leaves_no_second_gate(build_flow, monkeypatch, by, again):  # noqa: F811
    r = Round(build_flow, by)
    gate, flow = r.gate(), r.f.c.app.state.flow
    checking, merged = threading.Event(), threading.Event()
    real_check, real_merge, asked = checks.merged_with_main, merge.merge_task, []

    def check(*a, **kw):  # of the second request: it goes on when the merge has ended
        checking.set()
        assert merged.wait(30)
        return real_check(*a, **kw)

    def merge_task(*a, **kw):  # of the approved gate: it goes on when the second request is in its check
        if again == "a person asks":
            asked.append(pool.submit(r.f.post, f"/tasks/{r.tid}/merge-request"))
        else:
            r.f.c.portal.call(flow.pick_up_left_work)
        assert checking.wait(30)
        return real_merge(*a, **kw)

    monkeypatch.setattr(checks, "merged_with_main", check)
    monkeypatch.setattr(merge, "merge_task", merge_task)
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        assert r.decide(gate, by) is None and r.f.task(r.tid)["status"] == "done"
        merged.set()
        if asked:
            assert asked[0].result(30).json()["error"]["code"] == "NOT_IN_REVIEW"
        else:
            r.f.until(lambda: r.actions("auto merge request failed") or len(merge_gates(r.f)) > 1, "the second request ends")
    assert merge_gates(r.f) == [("approved", gate["payload"]["head"])]


def test_no_merge_can_end_between_the_last_look_at_the_task_and_the_new_gate(build_flow, monkeypatch):  # noqa: F811
    """A merge writes to the database when it ends. That waits from the look at the task on until the gate is stored."""
    r = Round(build_flow)
    flow, said = r.f.c.app.state.flow, []
    close = flow._close_older_gate

    def close_older_gate(*a):  # the step between the two
        with contextlib.closing(sqlite3.connect(r.f.c.app.state.db_path, timeout=0)) as other:
            try:
                other.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as e:
                said.append(str(e))
        return close(*a)

    monkeypatch.setattr(flow, "_close_older_gate", close_older_gate)
    r.gate()
    assert said == ["database is locked"]
