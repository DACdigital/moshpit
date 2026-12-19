"""A failed review step shows up: a stuck task, a card with the cause and the fix, a message to the lead.
Your move never says "All quiet" while a task is stalled or stuck, and a card button never leads to the screen
the card is shown on."""

import pytest

from moshpit.flow import next_action
from moshpit.gates import tasks
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests.flow_env import GOOD_ADD, PLAN, builder

OLD = "2020-01-01T00:00:00+00:00"


@pytest.fixture
def build_flow(build_api):
    client, f = build_api()
    with client:
        yield f


def _clear_test_command(f):
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET test_command = NULL WHERE id = 'demo'")
        c.commit()


def test_a_review_step_that_fails_marks_the_task_and_tells_the_card_and_the_lead(build_flow):
    f = build_flow
    _clear_test_command(f)
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
    tid = f.plan_and_approve_specs(PLAN)[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.wait_task(tid, "stuck")
    card = f.until(lambda: (a := f.get("/next").json()["action"])["kind"] == "stuck" and a, "stuck card")
    assert tid in card["title"] and "Implement add()" in card["title"]
    assert "Set test_command in project.yaml" in card["detail"]
    f.until(lambda: [t for role, t in f.script.calls if role == "lead" and "Set test_command in project.yaml" in t
                     and tid in t], "message to the lead that names the task")
    stalled = f.get("/next").json()["stalled"]
    assert [(s["id"], s["hint"]) for s in stalled] == [(tid, card["detail"])]  # the panel and the card agree


def test_any_error_in_the_review_step_marks_the_task_stuck(build_flow, monkeypatch):
    f = build_flow

    def boom(*a, **k):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr("moshpit.flow.checks.run_checks", boom)
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
    tid = f.plan_and_approve_specs(PLAN)[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.wait_task(tid, "stuck")
    card = f.get("/next").json()["action"]
    assert card["kind"] == "stuck" and "RuntimeError" in card["detail"] and "disk on fire" not in card["detail"]  # the type, never the text


@pytest.fixture
def pid(conn, repo):
    write_template(repo, "Demo", "demo")
    sync_project(conn, repo)
    conn.execute("UPDATE project SET current_phase = 'build' WHERE id = 'demo'")
    conn.commit()
    return "demo"


def _task(conn, status, created_at=None):
    tid = tasks.create_task(conn, "demo", "Fix the thing", actor_id="t")
    conn.execute("UPDATE task SET status = ?, created_at = COALESCE(?, created_at) WHERE id = ?", (status, created_at, tid))
    conn.commit()
    return tid


@pytest.mark.parametrize("status,created", [("stuck", None), ("review", OLD), ("building", OLD)])
def test_the_card_is_never_all_quiet_while_a_task_is_stalled_or_stuck(conn, pid, status, created):
    tid = _task(conn, status, created)
    out = next_action.compute(conn, pid)
    assert [s["id"] for s in out["stalled"]] == [tid]
    act = out["action"]
    assert act["kind"] != "idle" and "All quiet" not in act["title"]
    assert tid in act["title"] and "Fix the thing" in act["title"]


def _discovery_start(conn):
    conn.execute("UPDATE project SET current_phase = 'discovery' WHERE id = 'demo'")


def _plan(conn):
    pass


def _dispatch(conn):
    _task(conn, "ready")


def _idle(conn):
    _task(conn, "done")


def _stuck(conn):
    _task(conn, "stuck")


def _design_start(conn):
    conn.execute("UPDATE project SET current_phase = 'design' WHERE id = 'demo'")


@pytest.mark.parametrize("setup", [_discovery_start, _design_start, _plan, _dispatch, _idle, _stuck])
def test_a_card_button_never_leads_to_the_screen_the_card_is_shown_on(conn, pid, setup):
    setup(conn)
    conn.commit()
    act = next_action.compute(conn, pid)["action"]
    if act.get("screen") is None:
        assert act.get("primary") is None  # no other screen: no button
    else:
        assert act["screen"] != "home" and act["primary"]
