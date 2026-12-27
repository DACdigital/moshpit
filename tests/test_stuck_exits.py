"""Every way a task goes stuck without a person asking tells the lead once, and no path or URL of the failure reaches
the card, the lead's message, the audit log or the database."""

import json
from types import SimpleNamespace

import pytest

from moshpit.flow import checks
from moshpit.gates.errors import GateError
from moshpit.privacy import short_reason
from tests.flow_env import make_api
from tests.test_flow import manual  # noqa: F401  (fixture)
from tests.test_merge_stall import PID, _ask, _lead_notices, ready  # noqa: F401  (fixture)

FAKE_PATH = "/srv/fakeproj/secret/app.py"
FAKE_URL = "https://fake.example/token/abc"
LEAK = f"cannot open {FAKE_PATH} from {FAKE_URL}"


def _mark_building(f, flow, tid):
    """The task is building for its agent, with a start that is queued: the state the run manager's exits work on."""
    agent = f.task(tid)["agent_id"]
    with flow.conn() as c:
        c.execute("UPDATE task SET status = 'building' WHERE project_id = ? AND id = ?", (PID, tid))
        c.execute("UPDATE agent SET task_id = ?, status = 'starting', step = 'queued' WHERE project_id = ? AND id = ?",
                  (tid, PID, agent))
        c.commit()
    return agent


def _run(f, coro_fn):
    f.c.portal.call(coro_fn)


def _fail_start(f, flow, tid):
    agent = _mark_building(f, flow, tid)
    e = SimpleNamespace(project_id=PID, run_id="r-1", agent_id=agent, task_id=tid, predecessor=None, lead=False)

    async def go():
        f.c.app.state.runs._fail_start(e, "start", LEAK)

    _run(f, go)


def _crashed_start(f, flow, tid):
    agent = _mark_building(f, flow, tid)
    live = SimpleNamespace(project_id=PID, run_id="r-1", agent_id=agent, task_id=tid)
    with flow.conn() as c:  # the adapter's own crashed event, as the manager records it: already scrubbed
        c.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, started_at, created_at)"
                  " VALUES (?,?,?,?,?,?,?,?)", (PID, "r-1", "u-1", agent, "build", "failed", "2020-01-01", "2020-01-01"))
        c.execute("INSERT INTO run_event (project_id, run_id, seq, uid, ts, kind, payload, created_at)"
                  " VALUES (?,?,?,?,?,?,?,?)",
                  (PID, "r-1", 1, "e-1", "2020-01-01", "error", json.dumps({"message": short_reason(LEAK)}), "2020-01-01"))
        c.commit()
    _run(f, lambda: f.c.app.state.runs._stick_failed_start(live))


def _lost_in_restart(f, flow, tid):
    _mark_building(f, flow, tid)
    f.c.app.state.runs.recover()
    _run(f, flow.tell_lead_of_boot_stuck)


def _auto_git_error(f, flow, tid):
    checks.merged_with_main = lambda *a, **k: {"ok": False, "reason": "error", "log_tail": LEAK}
    _ask(f, flow, tid)


def _auto_exception(f, flow, tid):
    def boom(*a, **k):
        raise RuntimeError(LEAK)

    checks.merged_with_main = boom
    _ask(f, flow, tid)


def _auto_gate_error(f, flow, tid):
    def refuse(c, pid, tid, **kw):
        raise GateError(409, "CHECKS_REQUIRED", LEAK)

    flow.request_merge = refuse
    _ask(f, flow, tid)


def _too_many_send_backs(f, flow, tid):
    checks.failed_runs = lambda c, pid, tid: flow.max_test_failures
    _run(f, lambda: flow._send_back(PID, tid, "tests failed", stuck_note=LEAK))


def _stalled_again(f, flow, tid):
    from moshpit import audit
    from moshpit.flow import stall

    with flow.conn() as c:  # the one restart the stalled pass already made in this phase
        audit.record(c, PID, stall.RESTARTED, "task", tid, {"kind": "review"}, actor_type="moshpit", actor_id="moshpit")
        c.commit()
    s = {"id": tid, "status": "review", "kind": "review", "role": "reviewer", "agent_id": None, "hint": LEAK}
    _run(f, lambda: flow._restart_stalled(PID, s))


EXITS = [_stalled_again, _fail_start, _crashed_start, _lost_in_restart, _auto_git_error, _auto_exception, _auto_gate_error,
         _too_many_send_backs]


def _all_text(f, flow):
    """The card, the lead's messages, the audit log and every table of the database, as one text."""
    parts = [str(f.get("/next").json())]
    parts += [t for role, t in f.script.calls if role == "lead"]
    with flow.conn() as c:
        parts += list(c.iterdump())
    return "\n".join(parts)


@pytest.mark.parametrize("exit_", EXITS, ids=lambda fn: fn.__name__.strip("_"))
def test_every_stuck_exit_tells_the_lead_once_and_leaks_no_path_or_url(ready, monkeypatch, exit_):  # noqa: F811
    f, flow, tid = ready
    monkeypatch.setattr(checks, "merged_with_main", checks.merged_with_main)  # restored after the test
    monkeypatch.setattr(checks, "failed_runs", checks.failed_runs)
    monkeypatch.setattr(flow, "request_merge", flow.request_merge)
    exit_(f, flow, tid)
    assert f.task(tid)["status"] == "stuck"
    f.until(lambda: _lead_notices(f, tid), "the lead is told")
    assert len(_lead_notices(f, tid)) == 1
    text = _all_text(f, flow)
    assert FAKE_PATH not in text and FAKE_URL not in text and "fakeproj" not in text and "fake.example" not in text


def test_a_task_lost_in_the_restart_is_told_to_the_lead_once_at_app_start(ready, tmp_path, repo, monkeypatch):
    """The startup hook is wired into the app, not only called by hand: the task recover() leaves stuck when the
    app installs is told to the lead once after the app starts, through the app's own on_startup list."""
    f, flow, tid = ready  # the first app: a project at Build with one task, in the DB the restarted app opens
    restarted, f2 = make_api(tmp_path, repo, monkeypatch, existing_project=True, auto_review=False)
    _mark_building(f, flow, tid)  # the start was lost: the task building, its agent starting with the start queued
    f2.c.app.state.runs.recover()  # the restarted app's install: the task goes stuck, the boot list holds the loss
    assert f2.task(tid)["status"] == "stuck"
    with restarted:  # the app starts: its on_startup list runs the hook that tells the lead
        f2.until(lambda: _lead_notices(f2, tid), "the lead is told")
        assert len(_lead_notices(f2, tid)) == 1
