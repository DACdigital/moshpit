"""`discovery_gate` raises the gate at the end of Discovery in an autonomous project once everything for it is
there, says what is missing while somebody works on it, and stops with a reason when nobody does."""

import json
import threading
from functools import partial
from importlib import resources

import pytest

from moshpit.flow import autopilot, discovery
from moshpit.gates import approvals
from tests.flow_env import ESTIMATE, _analyst_script, _architect_script, _lead_script, make_api
from tests.test_approvals import set_rules
from tests.waiting import hold_open

STEP = "discovery_gate"


@pytest.fixture
def flow(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.script.on.update({"analyst": _analyst_script, "architect": _architect_script, "lead": _lead_script})
        yield f


@pytest.fixture(autouse=True)
def no_reminders(monkeypatch):
    """This file is about the gate itself: with nobody to remind, a quiet crew is a give-up at once. The reminders
    that come first have their own file."""
    monkeypatch.setattr(autopilot, "_owed", lambda *args: {})


def template_role(name):
    return resources.files("moshpit").joinpath("template", "default", "roles", f"{name}.md").read_text()


def autonomous(f):
    f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "autonomous"}))


def switch_on(monkeypatch):
    monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", True)


def quiet(f):
    mgr = f.c.app.state.runs
    f.until(lambda: not any(mgr.role_busy("demo", r) for r in ("analyst", "architect", "lead")), "crew idle")


def talk(f, stage="ready"):
    f.ok(f.post("/discovery/messages", {"text": "A tiny add function."}), 202)
    f.until(lambda: f.get("/discovery").json()["stage"] == stage, stage)
    quiet(f)


@pytest.fixture
def ready(flow, monkeypatch):
    """A finished Discovery with no gate, in an autonomous project with the flow on."""
    talk(flow)
    autonomous(flow)
    switch_on(monkeypatch)
    return flow


def step(f):
    with f.c.app.state.flow.conn() as c:
        return f.c.portal.call(autopilot.discovery_gate, f.c.app.state.flow, c, "demo")


def advance(f):
    f.c.portal.call(autopilot.advance, f.c.app.state.flow, "demo")


def gates(f):
    return f.sql("SELECT status FROM approval WHERE gate = 'phase' AND json_extract(payload, '$.phase_id') = 'discovery'")


def gave_up(f):
    return [json.loads(r["detail"])["reason"] for r in f.sql(
        "SELECT detail FROM audit_event WHERE action = 'autopilot gave up' AND object_id = ? ORDER BY id", STEP)]


def estimate_file(f):
    return discovery.estimate_path(f.repo)


def kill_crew(f):
    for run in f.sql("SELECT r.id FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
                     " WHERE r.ended_at IS NULL AND a.role_id IN ('analyst', 'architect')"):
        f.c.portal.call(f.c.app.state.runs.stop, "demo", run["id"])
    write(f, "DELETE FROM stop_work")


def write(f, query):
    with f.c.app.state.flow.conn() as c:
        c.execute(query)
        c.commit()


def question(f, blocking):
    flow = f.c.app.state.flow
    with flow.conn() as c:
        approvals.raise_gate(c, flow.bus, "demo", "question", "Which one?",
                             payload={"question": "Which one?", "blocking": blocking})


def test_advance_raises_the_gate_once(ready):
    f = ready
    advance(f)
    advance(f)
    assert [g["status"] for g in gates(f)] == ["open"] and gave_up(f) == []


def test_a_person_who_signed_first_leaves_one_gate(ready):
    f = ready
    f.ok(f.post("/discovery/sign"), 201)
    assert step(f) is None
    assert len(gates(f)) == 1


@pytest.mark.parametrize("off", ["supervised", "switch off"])
def test_nothing_changes_without_the_flow(flow, monkeypatch, off):
    if off == "switch off":
        monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", False)
    talk(flow)
    if off == "supervised":
        switch_on(monkeypatch)
    else:
        autonomous(flow)
        gates_before = len(gates(flow))
        assert gates_before == 0
    advance(flow)
    assert gates(flow) == [] and gave_up(flow) == []


def test_a_withdrawn_gate_is_not_raised_again(ready):
    f = ready
    advance(f)
    f.ok(f.decide(f.approvals("phase")[0]["id"], "withdraw"))
    advance(f)
    assert [g["status"] for g in gates(f)] == ["withdrawn"] and gave_up(f) == []


@pytest.mark.parametrize("blocking", [True, False])
def test_only_a_blocking_question_holds_the_gate(ready, blocking):
    f = ready
    question(f, blocking)
    out = step(f)
    assert len(gates(f)) == (0 if blocking else 1)
    assert gave_up(f) == []
    if blocking:
        assert "question" in out


def test_no_estimate_gives_up_once_and_a_new_one_opens_the_gate(ready):
    f = ready
    text = estimate_file(f).read_text()
    estimate_file(f).unlink()
    assert "no estimate" in step(f)
    step(f)
    assert len(gave_up(f)) == 1 and "no estimate" in gave_up(f)[0] and gates(f) == []
    card = f.get("/next").json()["action"]
    assert card["title"] == "moshpit stopped trying" and "no estimate" in card["detail"]
    f.until(lambda: any("moshpit stopped trying the Discovery gate" in t for r, t in f.script.calls if r == "lead"),
            "lead told")
    estimate_file(f).write_text(text)
    assert step(f) is None and gates(f) == []  # nothing in Discovery moved: the give-up stands
    flow = f.c.app.state.flow
    with flow.conn() as c:
        discovery.write_estimate(c, flow.bus, flow.project(c, "demo"), ESTIMATE, actor_type="agent", actor_id="A-02")
    step(f)
    assert len(gates(f)) == 1
    assert f.sql("SELECT 1 FROM audit_event WHERE action = 'autopilot give-up cleared' AND object_id = ?", STEP)


def test_a_section_that_is_not_complete_is_named(ready):
    f = ready
    flow = f.c.app.state.flow
    with flow.conn() as c:
        discovery.update_section(c, flow.bus, flow.project(c, "demo"), "goal", None, False,
                                 actor_type="human", actor_id="me", doc="brief")
    step(f)
    assert "brief" in gave_up(f)[0] and gates(f) == []


def test_a_working_crew_is_waited_for(ready):
    f = ready
    estimate_file(f).unlink()
    release = threading.Event()

    async def held(client, text, tools):
        await hold_open(release)

    f.script.on["analyst"] = held
    f.ok(f.post("/discovery/messages", {"text": "One more thing."}), 202)
    f.until(lambda: f.c.app.state.runs.role_busy("demo", "analyst"), "busy")
    try:
        assert "analyst is working" in step(f)
        assert gave_up(f) == [] and gates(f) == []
    finally:
        release.set()


@pytest.mark.parametrize("hold", ["paused", "analyst stopped"])
def test_a_stop_or_a_pause_holds_the_gate(ready, hold):
    f = ready
    if hold == "paused":
        f.ok(f.post("/build/dispatcher/pause", {"reason": "a break"}))
    else:
        write(f, "INSERT INTO stop_work (project_id, work, stopped_at) SELECT project_id, id, '2026-01-01T10:00:00+00:00' FROM agent"
                    " WHERE role_id = 'analyst'")
    assert step(f) is None
    assert gates(f) == [] and gave_up(f) == []


def test_a_rule_that_refuses_the_gate_stops_once(ready):
    f = ready
    flow = f.c.app.state.flow
    with flow.conn() as c:
        set_rules(c, "demo", ("phase", "deny", None, None), autonomy="autonomous")
        c.commit()
    step(f)
    step(f)
    assert len(gave_up(f)) == 1 and "rule" in gave_up(f)[0]


@pytest.mark.parametrize("silent", [False, True])
def test_a_verdict_nobody_will_give(flow, monkeypatch, silent):
    async def nothing(client, text, tools):
        return None

    flow.script.on["lead"] = nothing
    talk(flow, "verdict")
    autonomous(flow)
    switch_on(monkeypatch)
    if silent:
        write(flow, "UPDATE discovery SET lead_silent = 1")
    step(flow)
    assert gates(flow) == []
    assert ("did not answer" if silent else "verdict is missing") in gave_up(flow)[0]


def test_a_verdict_that_says_not_yet_is_reported(ready):
    f = ready
    write(f, "UPDATE discovery SET verdict = json_set(verdict, '$.best', json('false'))")
    step(f)
    assert "not yet" in gave_up(f)[0] and gates(f) == []


def test_a_crew_that_is_gone_is_reported(flow, monkeypatch):
    async def nothing(client, text, tools):
        return None

    flow.script.on.update({"analyst": nothing, "architect": nothing})
    talk(flow, "working")
    kill_crew(flow)
    autonomous(flow)
    switch_on(monkeypatch)
    step(flow)
    assert "not marked" in gave_up(flow)[0]


def test_before_the_first_message_moshpit_just_waits(flow, monkeypatch):
    autonomous(flow)
    switch_on(monkeypatch)
    assert step(flow) is None
    assert gave_up(flow) == []


def test_the_verdict_asks_for_the_same_things(flow, monkeypatch):
    async def no_estimate(client, text, tools):
        await _architect_script(client, text, tools)
        estimate_file(flow).unlink(missing_ok=True)

    flow.script.on["architect"] = no_estimate
    autonomous(flow)
    switch_on(monkeypatch)
    talk(flow)
    assert gates(flow) == []


@pytest.mark.parametrize("when", ["reopened", "closing", "past Discovery"])
def test_moshpit_leaves_the_step_alone(ready, monkeypatch, when):
    f = ready
    estimate_file(f).unlink()
    if when == "reopened":
        write(f, "UPDATE phase SET status = 'reopened' WHERE id = 'discovery'")
    elif when == "closing":
        monkeypatch.setattr(f.c.app.state.runs, "_closing", True)
    else:
        write(f, "UPDATE project SET current_phase = 'design'")
    assert step(f) is None
    assert gates(f) == [] and gave_up(f) == []


@pytest.mark.parametrize("silent", [False, True])
def test_the_lead_at_work_on_a_verdict_is_waited_for(flow, monkeypatch, silent):
    release = threading.Event()

    async def held(client, text, tools):
        await hold_open(release)

    flow.script.on["lead"] = held
    flow.ok(flow.post("/discovery/messages", {"text": "A tiny add function."}), 202)
    mgr = flow.c.app.state.runs
    flow.until(lambda: mgr.role_busy("demo", "lead") and not mgr.role_busy("demo", "analyst")
               and not mgr.role_busy("demo", "architect"), "only the lead")
    autonomous(flow)
    switch_on(monkeypatch)
    if silent:  # the asks are used up, but the turn may still bring the verdict
        write(flow, "UPDATE discovery SET lead_silent = 1")
    try:
        assert "the lead is working" in step(flow)
        assert gave_up(flow) == []
    finally:
        release.set()


def test_a_persons_sign_ends_the_give_up(ready):
    f = ready
    estimate_file(f).unlink()
    step(f)
    f.ok(f.post("/discovery/sign"), 201)
    with f.c.app.state.flow.conn() as c:
        assert not autopilot.gave_up(c, "demo", STEP)


def cleared(f):
    return f.sql("SELECT 1 FROM audit_event WHERE action = 'autopilot give-up cleared' AND object_id = ?", STEP)


def answers_the_note(first):
    async def script(client, text, tools):
        if "sent Discovery back" in text:
            await tools.discovery_ready("fixed")
        else:
            await first(client, text, tools)

    return script


def turn_down(f, how):
    """The first gate of a finished Discovery is raised, then turned down in one of three ways."""
    advance(f)
    aid = f.approvals("phase")[0]["id"]
    if how == "person":
        f.ok(f.decide(aid, "reject", note="Too wide"))
    elif how == "lead":
        engine = f.c.app.state.runs.gate
        lead = f.sql("SELECT id FROM agent WHERE role_id = 'lead'")[0]["id"]
        f.c.portal.call(partial(engine.decide, aid, "reject", "Too wide", lead, project_id="demo"))
    else:
        f.ok(f.decide(aid, "withdraw"))
        f.ok(f.post("/discovery/send-back", {"note": "Too wide"}), 201)


def nothing_on_its_way(f):
    f.until(lambda: not f.c.app.state.flow.step_on_way("demo"), "notes delivered")
    quiet(f)


@pytest.mark.parametrize("how", ["person", "lead", "send back"])
def test_a_crew_that_does_nothing_after_a_gate_is_reported(ready, how):
    f = ready
    turn_down(f, how)
    nothing_on_its_way(f)
    step(f)
    step(f)
    assert len(gave_up(f)) == 1 and "not marked ready" in gave_up(f)[0]


@pytest.mark.parametrize("how", ["person", "lead", "send back"])
def test_the_round_after_a_gate_reaches_the_next_gate(ready, how):
    f = ready
    f.script.on.update({"analyst": answers_the_note(_analyst_script), "architect": answers_the_note(_architect_script)})
    turn_down(f, how)
    f.until(lambda: f.get("/discovery").json()["stage"] == "ready", "ready again")
    nothing_on_its_way(f)
    advance(f)
    assert len(gates(f)) == 2 and gates(f)[-1]["status"] == "open" and gave_up(f) == []


@pytest.mark.parametrize("on_the_way", ["challenge", "verdict ask", "fix note", "send-back note"])
def test_nothing_is_reported_while_a_step_is_on_its_way(flow, monkeypatch, on_the_way):
    f = flow
    mgr_flow = f.c.app.state.flow
    hang = threading.Event()

    async def held(*args, **kwargs):
        await hold_open(hang)
        return False

    async def says_not_yet(client, text, tools):
        if "Discovery verdict" in text:
            await tools.verdict_write(False, "Not yet.", ["Narrow it"])

    if on_the_way == "send-back note":
        talk(f)  # flow off: no gate is raised at this verdict
    autonomous(f)
    switch_on(monkeypatch)
    if on_the_way == "send-back note":
        monkeypatch.setattr(mgr_flow, "_deliver", held)
        f.ok(f.post("/discovery/send-back", {"note": "Cut it"}), 201)
    else:
        if on_the_way == "fix note":
            f.script.on["lead"] = says_not_yet
            real = mgr_flow._deliver

            async def deliver(pid, role, text, **kwargs):
                return await (held() if "Fix round" in text else real(pid, role, text, **kwargs))

            monkeypatch.setattr(mgr_flow, "_deliver", deliver)
        else:
            monkeypatch.setattr(mgr_flow, "_deliver" if on_the_way == "challenge" else "_ask_lead", held)
        f.ok(f.post("/discovery/messages", {"text": "A tiny add function."}), 202)
        stage_then = {"challenge": "challenge", "verdict ask": "verdict", "fix note": "working"}[on_the_way]
        f.until(lambda: f.get("/discovery").json()["stage"] == stage_then
                and (on_the_way != "fix note" or f.sql("SELECT 1 FROM audit_event WHERE action = 'opened fix round'")),
                stage_then)
    quiet(f)
    try:
        assert "on its way" in step(f)
        assert gave_up(f) == []
        f.c.portal.call(lambda: [t.cancel() for t in mgr_flow.background])  # a restart loses the step
        f.until(lambda: not mgr_flow.step_on_way("demo"), "lost")
        step(f)
        assert len(gave_up(f)) == 1
    finally:
        hang.set()


def test_an_unanswered_question_does_not_hold_a_finished_discovery(ready):
    f = ready
    run = next(v for v in f.c.app.state.runs.live.values() if v.role_id == "analyst")
    run.asks["AP-9"] = None  # moshpit_ask: no answer in time, the turn went on and ended
    advance(f)
    assert len(gates(f)) == 1
    run.asks.clear()


def test_a_question_is_named_while_discovery_is_not_complete(ready):
    f = ready
    estimate_file(f).unlink()
    write(f, "INSERT INTO approval (project_id, id, uid, gate, title, agent_id, payload, configured_mode, mode, status,"
             " created_at) SELECT project_id, 'AP-9', 'u9', 'stuck', 'Which?', id, '{}', 'human', 'human', 'open', 'now'"
             " FROM agent WHERE role_id = 'architect'")
    assert step(f) == "The architect's question waits for your answer."
    assert gave_up(f) == []


def test_a_gate_somebody_opened_in_between_is_no_give_up(ready, monkeypatch):
    f = ready
    f.ok(f.post("/discovery/sign"), 201)
    monkeypatch.setattr(autopilot, "_gate_stands", lambda *a: False)
    assert step(f) is None
    assert gave_up(f) == []


def test_a_sign_that_fails_after_its_lock_is_reported(ready):
    f = ready
    write(f, "UPDATE phase SET exit_gate = 'none' WHERE id = 'discovery'")
    step(f)
    assert "no exit gate" in gave_up(f)[0]


def test_a_refused_sign_of_a_person_does_not_end_the_give_up(ready):
    f = ready
    with f.c.app.state.flow.conn() as c:
        set_rules(c, "demo", ("phase", "deny", None, None), autonomy="autonomous")
        c.commit()
    step(f)
    f.post("/discovery/sign")
    step(f)
    assert len(gave_up(f)) == 1 and not cleared(f)


def test_a_send_back_ends_the_give_up_at_once(ready):
    f = ready
    estimate_file(f).unlink()
    step(f)
    f.ok(f.post("/discovery/send-back", {"note": "Again"}), 201)
    assert cleared(f)


def test_a_working_fetcher_is_waited_for(ready, monkeypatch):
    f = ready
    estimate_file(f).unlink()
    monkeypatch.setattr(f.c.app.state.runs, "role_busy", lambda pid, role, **kw: role == "fetcher")
    assert "fetcher is working" in step(f)
    assert gave_up(f) == []


def test_an_estimate_that_is_not_yaml_is_reported(ready):
    f = ready
    estimate_file(f).write_text("epics: [")
    step(f)
    step(f)
    assert len(gave_up(f)) == 1 and "not valid YAML" in gave_up(f)[0]


def test_an_estimate_of_no_shape_does_not_stop_the_gate(ready):
    """The gate's read asks only whether an estimate is there, so a file a person edited into no shape is no reason for
    the gate to refuse: what is missing is named as usual, and the shape is refused by name where the estimate is read."""
    f = ready
    flow = f.c.app.state.flow
    with flow.conn() as c:
        discovery.update_section(c, flow.bus, flow.project(c, "demo"), "goal", None, False,
                                 actor_type="human", actor_id="me", doc="brief")
    estimate_file(f).write_text("epics:\n  - 1\n")
    step(f)
    assert "brief" in gave_up(f)[0] and "epic" not in gave_up(f)[0] and gates(f) == []


def test_nothing_is_reported_while_the_gate_is_open(ready):
    f = ready
    f.ok(f.post("/discovery/sign"), 201)
    estimate_file(f).unlink()
    assert step(f) is None
    assert gave_up(f) == []


@pytest.mark.parametrize("role", ["analyst", "architect"])
def test_a_turn_a_person_cut_stays_held(ready, role):
    f = ready
    estimate_file(f).unlink()
    write(f, "INSERT INTO audit_event (uid, project_id, ts, actor_type, actor_id, action, object_type, object_id, detail,"
             " created_at) SELECT 'cut-1', r.project_id, '2026-01-01', 'human', 'local', 'cut a turn', 'run', r.id, '{}',"
             " '2026-01-01' FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
             f" WHERE a.role_id = '{role}' ORDER BY r.rowid DESC LIMIT 1")
    assert step(f) is None
    assert gates(f) == [] and gave_up(f) == []


def test_a_message_on_its_way_is_waited_for(ready, monkeypatch):
    f = ready
    estimate_file(f).unlink()
    release, service = threading.Event(), f.c.app.state.flow

    async def slow(*args, **kw):
        await hold_open(release)

    monkeypatch.setattr(service, "_deliver", slow)
    f.ok(f.post("/discovery/messages", {"text": "One more thing.", "to": "analyst"}), 202)
    try:
        assert "a step is on its way" in step(f)
        assert gave_up(f) == []
    finally:
        release.set()


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("who", ["person", "lead"])
def test_a_rejected_gate_does_not_come_back_before_its_verdict_is_cleared(tmp_path, repo, monkeypatch, who, restart):
    """The reject is stored first and the ready verdict is cleared after it. Here the second write never happens."""
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.script.on.update({"analyst": _analyst_script, "architect": _architect_script, "lead": _lead_script})
        talk(f)
        autonomous(f)
        switch_on(monkeypatch)
        monkeypatch.setattr(f.c.app.state.flow, "discovery_rejected", lambda c, a: {})
        turn_down(f, who)
        if not restart:
            assert step(f) is None
            assert [g["status"] for g in gates(f)] == ["rejected"]
    if restart:
        client, f = make_api(tmp_path, repo, monkeypatch, existing_project=True)
        with client:
            assert step(f) is None
            assert [g["status"] for g in gates(f)] == ["rejected"]
            f.ok(f.post("/discovery/send-back", {"note": "Too wide"}), 201)  # a person can still go on


def held_by(f):
    with f.c.app.state.flow.conn() as c:
        return autopilot.held(c, "demo", "discovery_gate")


@pytest.mark.parametrize("role", ["analyst", "architect"])
@pytest.mark.parametrize("way,released", [("chat", True), ("send back", True), ("reject", True), ("lead reject", False),
                                          ("outside agent", False)])
def test_a_person_who_goes_on_releases_the_turn_they_cut(ready, role, way, released):
    f = ready
    if way.endswith("reject"):
        advance(f)
    release, turns = threading.Event(), []

    async def first_held(client, text, tools):
        turns.append(text)
        if len(turns) == 1:
            await hold_open(release)

    f.script.on[role] = first_held
    f.ok(f.post("/discovery/messages", {"text": "One more thing.", "to": role}), 202)
    f.until(lambda: turns, "the turn")
    f.ok(f.post(f"/runs/{f.c.app.state.flow.live_run('demo', role)}/interrupt"), 202)
    release.set()
    f.until(lambda: not f.c.app.state.runs.role_busy("demo", role), "cut")
    assert "You cut" in held_by(f)
    if way == "chat":
        f.ok(f.post("/discovery/messages", {"text": "Go on.", "to": role}), 202)
    elif way == "send back":
        f.ok(f.post("/discovery/send-back", {"note": "Keep it small"}), 201)
    elif way == "reject":
        f.ok(f.decide(f.approvals("phase")[0]["id"], "reject", note="Too wide"))
    elif way == "lead reject":
        engine = f.c.app.state.runs.gate
        lead = f.sql("SELECT id FROM agent WHERE role_id = 'lead'")[0]["id"]
        aid = f.approvals("phase")[0]["id"]
        f.c.portal.call(partial(engine.decide, aid, "reject", "Too wide", lead, project_id="demo"))
    else:
        f.c.portal.call(f.c.app.state.flow.discovery_message, "demo", "Go on.", role)
    f.until(lambda: len(turns) > 1, "the text reached the run")
    nothing_on_its_way(f)
    assert (held_by(f) is None) == released


def test_a_cut_of_an_idle_run_holds_nothing(ready):
    f = ready
    mgr, run = f.c.app.state.runs, f.c.app.state.flow.live_run("demo", "analyst")
    f.until(lambda: not mgr.role_busy("demo", "analyst"), "idle")
    f.ok(f.post(f"/runs/{run}/interrupt"), 202)
    assert held_by(f) is None and not mgr.live["demo", run].cut_by_person


def test_the_lead_rejects_what_the_crew_can_repair(ready):
    f = ready
    role = template_role("lead")
    assert "reject the gate: the reason names each failed check and what to change" in role
    assert "Escalate only what a person must decide" in role
    assert "If a check fails again after you rejected the gate for it, escalate." in role
    advance(f)
    turns = {"analyst": [], "architect": []}

    def keep(name):
        async def turn(client, text, tools):
            turns[name].append(text)

        return turn

    f.script.on.update({name: keep(name) for name in turns})
    engine = f.c.app.state.runs.gate
    lead = f.sql("SELECT id FROM agent WHERE role_id = 'lead'")[0]["id"]
    reason = "task_size failed: T3 is 60 h, split it."
    f.c.portal.call(partial(engine.decide, f.approvals("phase")[0]["id"], "reject", reason, lead, project_id="demo"))
    f.until(lambda: all(turns.values()), "both are woken")
    assert all(reason in got[0] for got in turns.values())


def test_a_cut_on_its_way_holds_the_gate(ready, monkeypatch):
    f = ready
    mgr, run = f.c.app.state.runs, f.c.app.state.flow.live_run("demo", "analyst")
    release, turns = threading.Event(), []
    reached, answer = threading.Event(), threading.Event()

    async def first_held(client, text, tools):
        turns.append(text)
        await hold_open(release)

    f.script.on["analyst"] = first_held
    real = mgr.adapter.interrupt

    async def slow(handle):
        reached.set()
        await hold_open(answer)
        await real(handle)

    f.ok(f.post("/discovery/messages", {"text": "One more thing.", "to": "analyst"}), 202)
    f.until(lambda: turns, "the turn")
    monkeypatch.setattr(mgr.adapter, "interrupt", slow)
    cut = f.c.portal.start_task_soon(mgr.interrupt, "demo", run)
    assert reached.wait(10)
    release.set()  # the turn ends before the CLI has answered the cut
    f.until(lambda: not mgr.role_busy("demo", "analyst"), "the turn is over")
    assert step(f) is None and gates(f) == []
    answer.set()
    cut.result(10)
