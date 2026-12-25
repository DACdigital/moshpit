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


@pytest.mark.parametrize("payload", [{}, {"phase_id": "design"}, {"version": 1}, {"version": "1"}])
def test_the_design_gate_has_one_way_in(flow, payload):
    f = flow
    r = f.post("/approvals", {"gate": "phase", "title": "t", "payload": payload})
    assert r.status_code == 409 and r.json()["error"]["code"] == "USE_DESIGN_APPROVE", r.text
    assert f.phase()["design"] == "active"
    assert [a["payload"]["phase_id"] for a in f.approvals("phase")] == []


def test_another_phase_gate_is_not_refused_as_the_design_gate(flow):
    r = flow.post("/approvals", {"gate": "phase", "title": "t", "payload": {"phase_id": "discovery"}})
    assert r.json()["error"]["code"] == "PHASE_NOT_ACTIVE", r.text


def test_two_screens_saved_at_once_are_both_listed(flow, monkeypatch):
    f = flow
    both = threading.Barrier(2, timeout=WAIT_S)

    def render_together(*a, **kw):  # the browser is the boundary: neither save goes on before the other is here
        both.wait()
        _fake_render_png(*a, **kw)

    monkeypatch.setattr(render, "render_png", render_together)
    threads = [threading.Thread(target=lambda s=s: asyncio.run(
        service(f).design_write(PID, "designer-1", s, CHANGED, None))) for s in ("aa", "bb")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(WAIT_S)
    assert [s["id"] for s in design.read_screens(f.repo, 1)] == ["aa", "bb", "home"]


def test_a_screen_list_that_went_bad_during_the_render_is_refused(flow, monkeypatch):
    f = flow
    listed = f.repo / ".moshpit/design/v1/screens.yaml"

    def spoil(*a, **kw):
        listed.write_text("screens: [")
        _fake_render_png(*a, **kw)

    monkeypatch.setattr(render, "render_png", spoil)
    refused(lambda: save_screen(f), "UNSAFE_DESIGN_PATH")
    assert listed.read_text() == "screens: ["


def approve_as_agent(f, aid):
    """An outside agent decides: a decision a person can reverse."""
    with service(f).conn() as c:
        approvals.decide(c, service(f).bus, PID, aid, "approve", decider_kind="mcp", decider_id="x", reason="ok")


def reverse(f, aid):
    f.ok(f.post(f"/approvals/{aid}/reverse", {"note": "not this"}))


def approve_next_version(f):
    f.ok(f.post("/design/request-changes", {"note": "not this"}), 201)
    f.until(lambda: f.get("/design").json()["current"] == 2, "v2")
    f.until(lambda: (f.repo / ".moshpit/design/v2/screens.yaml").exists(), "v2 has a screen")
    f.ok(f.decide(f.until(lambda: f.post("/design/approve").json().get("approval"), "v2 gate")["id"]))


@pytest.mark.parametrize("at", ["queued", "check", "start"])
def test_a_planner_not_yet_up_does_not_survive_the_reverse(flow, at):
    f = flow
    mgr = f.c.app.state.runs
    aid = raise_design_gate(f)
    approve_as_agent(f, aid)
    release, reached, approved, started = threading.Event(), threading.Event(), threading.Event(), []

    async def planner(client, text, tools):
        await hold_open(approved)  # a planner that lives on writes its old plan under the next approval
        await tools.plan_write(PLAN)

    f.script.on["planner"] = planner
    if at == "queued":
        mgr.global_cap = 0  # no free slot
    else:
        mgr.auth_check = True
        real = getattr(mgr.adapter, at)

        async def held(arg):
            if not reached.is_set():
                reached.set()
                await hold_open(release)
            return await real(arg)

        setattr(mgr.adapter, at, held)
    t = threading.Thread(target=lambda: started.append(f.post("/planning/start").json()))
    t.start()
    try:
        if at == "queued":
            t.join(WAIT_S)
            assert mgr.queued(PID)
        else:
            assert reached.wait(WAIT_S)
        reverse(f, aid)
        f.get("/design")  # the loop has turned: the stop has run
    finally:
        release.set()
        t.join(WAIT_S)
    if at == "queued":
        assert not mgr.queued(PID)
        mgr.global_cap = None
    else:
        f.until(lambda: f.get(f"/runs/{started[0]['id']}").json()["status"] == "interrupted", "planner stopped")
    approve_next_version(f)
    approved.set()
    assert not mgr.queued(PID) and not [r for r in mgr.live.values() if r.role_id == "planner"]
    assert not f.sql("SELECT 1 FROM roadmap_item")


def test_reversing_another_approval_leaves_the_planner(flow):
    f = flow
    f.ok(f.decide(raise_design_gate(f)))
    release = threading.Event()

    async def planner(client, text, tools):
        await hold_open(release)

    f.script.on["planner"] = planner
    run = f.ok(f.post("/planning/start"), 201)["id"]
    try:
        spec = f.ok(f.post("/approvals", {"gate": "spec", "title": "t"}), 201)["id"]
        approve_as_agent(f, spec)
        reverse(f, spec)
        f.get("/design")  # the loop has turned: a stop would have run
        live = f.c.app.state.runs.live.values()
        assert [r.exit_reason for r in live if r.role_id == "planner"] == [None]  # nothing told it to end
    finally:
        release.set()


def test_reversing_the_design_approval_leaves_the_lead(flow):
    f = flow
    mgr = f.c.app.state.runs
    aid = raise_design_gate(f)
    approve_as_agent(f, aid)
    lead = mgr.lead_runs(PID)
    assert lead
    reverse(f, aid)
    f.get("/design")
    assert mgr.lead_runs(PID) == lead


def test_reversing_the_design_approval_stops_the_planner(flow):
    f = flow
    aid = raise_design_gate(f)
    approve_as_agent(f, aid)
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
