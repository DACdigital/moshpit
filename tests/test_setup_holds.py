"""A person's hold set while a run start waits for the setup command counts: for the task being set up, and for the
tasks the same dispatcher pass would start after it. The setup command is a fake that waits for the test."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from moshpit import audit, sandbox, stops
from moshpit.flow import replan
from tests.command_store import set_command
from tests.test_dispatcher import ids, ready3  # noqa: F401 (the fixture)


@pytest.fixture
def waiting_setup(ready3, monkeypatch):  # noqa: F811
    """The first setup command waits for `end`; `started` says it runs."""
    started, end = threading.Event(), threading.Event()

    def run(cmd, **kw):
        started.set()
        return sandbox.RunResult(0 if end.wait(20) else 99)

    monkeypatch.setattr(sandbox, "network_refusal", lambda: None)
    monkeypatch.setattr(sandbox, "run_project_command", run)
    with ready3.c.app.state.flow.conn() as c:
        set_command(c, "setup", "true", pid="demo")
    yield ready3, started, end
    end.set()


def held_during_the_first_setup(f, started, end, tid):
    with ThreadPoolExecutor(1) as pool:
        passing = pool.submit(f.post, "/build/dispatcher/pass")
        assert started.wait(20)
        f.ok(f.post(f"/tasks/{tid}/dispatch-hold", json={"reason": "not yet"}))
        end.set()
        return f.ok(passing.result(30))


@pytest.mark.parametrize("held, starts", [(0, [2]), (2, [0])], ids=["its own setup", "a later task of the pass"])
def test_a_task_held_while_setup_runs_is_not_started(waiting_setup, held, starts):
    f, started, end = waiting_setup
    tasks = ids(f)  # the pass starts the first and the third; the second waits for the only agent of its role
    r = held_during_the_first_setup(f, started, end, tasks[held])
    started_ids = [x["task_id"] for x in r["started"]]
    assert tasks[held] not in started_ids
    assert all(tasks[i] in started_ids for i in starts)
    said = {w["task_id"]: w["reason"] for w in r["waiting"]}[tasks[held]]
    assert said.endswith(": not yet") if held else "changed while its start was prepared" in said


def test_a_later_task_whose_item_is_replanned_while_setup_runs_is_not_started(waiting_setup, monkeypatch):
    f, started, end = waiting_setup
    tasks = ids(f)
    with ThreadPoolExecutor(1) as pool:
        passing = pool.submit(f.post, "/build/dispatcher/pass")
        assert started.wait(20)
        monkeypatch.setattr(f.c.app.state.flow, "replan_state",
                            lambda c, pid: {"items": {"R-3"}, "proposal": "P-1"})
        end.set()
        r = f.ok(passing.result(30))
    assert [x["task_id"] for x in r["started"]] == [tasks[0]]
    assert {w["task_id"]: w["reason"] for w in r["waiting"]}[tasks[2]] == "its item is being replanned for P-1"


def test_a_later_task_whose_item_waits_for_an_answers_replan_while_setup_runs_is_not_started(waiting_setup):
    f, started, end = waiting_setup
    tasks = ids(f)
    with ThreadPoolExecutor(1) as pool:
        passing = pool.submit(f.post, "/build/dispatcher/pass")
        assert started.wait(20)
        with f.c.app.state.flow.conn() as c:
            audit.record(c, "demo", replan.ASKED, "approval", "AP-9", {"decision": "D-9", "note": "R-3", "items": ["R-3"]},
                         actor_type="agent", actor_id="A-01")
            stops.keep(c, "demo", "planner_note", ["demo", replan.answer_head("AP-9", "D-9")])  # kept with the ask
            c.commit()
        end.set()
        r = f.ok(passing.result(30))
    assert [x["task_id"] for x in r["started"]] == [tasks[0]]
    assert "replanned for AP-9" in {w["task_id"]: w["reason"] for w in r["waiting"]}[tasks[2]]
