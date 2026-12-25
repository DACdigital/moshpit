"""The design gate covers what was approved: screens and the plan cannot change around it."""

import asyncio
import contextlib
import sqlite3
import threading

import pytest

from moshpit import db
from moshpit.flow import design, render
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from tests.flow_env import MOCKUP, PLAN, _designer_script, _fake_render_png, make_api
from tests.waiting import WAIT_S, hold_open, until

PID = "demo"
CHANGED = MOCKUP.replace("Add", "Pay")


@pytest.fixture
def flow(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.sign_discovery()
        f.script.on["designer"] = _designer_script
        f.ok(f.post("/design/start"), 201)
        f.until(lambda: "Design v1: home" in f.git("log", "--format=%s"), "v1 saved")
        yield f


def service(f):
    return f.c.app.state.flow


def raise_design_gate(f):
    return f.ok(f.post("/design/approve"), 201)["approval"]["id"]


def save_screen(f, html=CHANGED, conn=None):
    """One screen written the way the designer's tool writes it."""
    flow = service(f)
    with contextlib.nullcontext(conn) if conn else flow.conn() as c:
        return design.write_mockup(c, flow.bus, flow.project(c, PID), "home", html, actor_type="agent",
                                   actor_id="designer-1")


def screen(f, version=1):
    return (f.repo / f".moshpit/design/v{version}/home.html").read_text()


def refused(call, code):
    with pytest.raises(GateError) as e:
        call()
    assert e.value.code == code, e.value.message


@pytest.mark.parametrize("decided", [None, "approve"])
def test_a_screen_cannot_change_under_an_open_or_approved_gate(flow, decided):
    f = flow
    aid = raise_design_gate(f)
    if decided:
        f.ok(f.decide(aid, decided))
    before = (screen(f), f.git("rev-parse", "HEAD"))
    refused(lambda: save_screen(f), "DESIGN_GATE" if not decided else "WRONG_PHASE")
    assert (screen(f), f.git("rev-parse", "HEAD")) == before


def test_an_approved_version_stays_closed_while_the_phase_is_design_again(flow):
    f = flow
    aid = raise_design_gate(f)
    f.ok(f.decide(aid))
    f.sql("SELECT 1")
    with service(f).conn() as c:  # the phase is Design again, the approval of v1 stands
        c.execute("UPDATE project SET current_phase = 'design' WHERE id = ?", (PID,))
        c.commit()
    refused(lambda: save_screen(f), "DESIGN_GATE")


def test_a_rejected_version_and_a_new_version_can_be_written(flow):
    f = flow
    f.ok(f.decide(raise_design_gate(f), "reject", note="bigger"))
    save_screen(f)
    assert screen(f) == CHANGED
    raise_design_gate(f)  # the gate of v1 is open again; a change request makes v2, which has no gate
    f.ok(f.post("/design/request-changes", {"note": "bigger"}), 201)
    f.until(lambda: f.get("/design").json()["current"] == 2, "v2")
    save_screen(f)
    assert screen(f, 2) == CHANGED


def test_a_gate_raised_while_a_screen_is_written_first_closes_the_version(flow):
    """Somebody else holds the write lock and raises the gate: the writer waits, then sees it."""
    f = flow
    holder = db.connect(service(f).db_path)
    holder.execute("BEGIN IMMEDIATE")
    wrote, waiting, out = screen(f), threading.Event(), []

    def writer():
        with service(f).conn() as c:
            c.set_trace_callback(lambda sql: sql.lstrip().upper().startswith(("BEGIN", "INSERT", "UPDATE"))
                                 and waiting.set())
            try:
                save_screen(f, conn=c)
                out.append("written")
            except GateError as e:
                out.append(e.code)

    t = threading.Thread(target=writer)
    t.start()
    try:
        assert waiting.wait(WAIT_S)
        holder.execute("INSERT INTO approval (project_id, id, uid, gate, title, payload, configured_mode, mode, status,"
                       " created_at) VALUES (?, 'AP-99', 'u99', 'phase', 't', '{\"phase_id\":\"design\",\"version\":1}',"
                       " 'human', 'human', 'open', '2026-01-01T00:00:00+00:00')", (PID,))
        holder.commit()
    finally:
        holder.close()
        t.join(WAIT_S)
    assert out == ["DESIGN_GATE"] and screen(f) == wrote


def test_the_gate_is_not_raised_while_a_screen_is_being_saved(flow, monkeypatch):
    f = flow
    rendering, release = threading.Event(), threading.Event()

    def slow_render(*a, **kw):  # the browser is the boundary: hold it in the middle of a save
        rendering.set()
        release.wait(WAIT_S)
        _fake_render_png(*a, **kw)

    monkeypatch.setattr(render, "render_png", slow_render)
    t = threading.Thread(target=lambda: asyncio.run(service(f).design_write(PID, "designer-1", "home", CHANGED, None)))
    t.start()
    try:
        assert rendering.wait(WAIT_S)
        r = f.post("/design/approve")
        assert r.status_code == 409 and r.json()["error"]["code"] == "DESIGN_SAVING", r.text
    finally:
        release.set()
        t.join(WAIT_S)
    raise_design_gate(f)


def test_a_failed_save_does_not_hold_the_gate(flow):
    f = flow
    refused(lambda: asyncio.run(service(f).design_write(PID, "designer-1", "Not A Screen", CHANGED, None)),
            "BAD_SCREEN")
    raise_design_gate(f)


def test_the_save_is_released_under_the_write_lock(flow):
    """So a gate raised after the release waits until the screen is listed."""
    f = flow
    held = []
    with service(f).conn() as c:
        design.write_mockup(c, service(f).bus, service(f).project(c, PID), "home", CHANGED, actor_type="agent",
                            actor_id="designer-1", saved=lambda: held.append(c.in_transaction))
    assert held == [True]


def test_two_callers_cannot_raise_two_design_gates(flow):
    f = flow
    holder = db.connect(service(f).db_path)
    holder.execute("BEGIN IMMEDIATE")
    waiting, out = threading.Event(), []

    def second():
        with service(f).conn() as c:
            c.set_trace_callback(lambda sql: sql.lstrip().upper().startswith(("BEGIN", "INSERT", "UPDATE"))
                                 and waiting.set())
            try:
                service(f).approve_design(c, PID, 1)
                out.append("raised")
            except (GateError, sqlite3.Error) as e:
                out.append(getattr(e, "code", type(e).__name__))

    t = threading.Thread(target=second)
    t.start()
    try:
        assert waiting.wait(WAIT_S)
        holder.execute("UPDATE phase SET status = 'at_gate' WHERE project_id = ? AND id = 'design'", (PID,))
        holder.commit()  # the first caller raised its gate
    finally:
        holder.close()
        t.join(WAIT_S)
    assert out == ["PHASE_NOT_ACTIVE"]
    assert not f.approvals("phase")


def test_the_plan_is_not_written_outside_build(flow):
    f = flow
    refused(lambda: asyncio.run(service(f).plan_write(PID, "planner-1", PLAN)), "WRONG_PHASE")
    assert not f.sql("SELECT 1 FROM roadmap_item") and not (f.repo / ".moshpit/roadmap.yaml").exists()


def test_reversing_the_design_approval_stops_the_planner(flow):
    f = flow
    aid = raise_design_gate(f)
    with service(f).conn() as c:  # an outside agent decides: a decision a person can reverse
        approvals.decide(c, service(f).bus, PID, aid, "approve", decider_kind="mcp", decider_id="x", reason="ok")
    release = threading.Event()

    async def planner(client, text, tools):
        await hold_open(release)

    f.script.on["planner"] = planner
    run = f.ok(f.post("/planning/start"), 201)["id"]
    try:
        f.ok(f.post(f"/approvals/{aid}/reverse", {"note": "not this"}))
        until(lambda: f.get(f"/runs/{run}").json()["status"] == "interrupted", "planner stopped")
    finally:
        release.set()
    assert not f.sql("SELECT 1 FROM stop_work")  # moshpit ended the run: nothing is held for a person
    assert f.phase()["design"] == "reopened"
