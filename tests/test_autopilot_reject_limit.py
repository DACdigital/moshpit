"""The lead may reject the Discovery gate of an autonomous project three times in a row. Then moshpit starts no new
round, raises no new gate, says why and waits for a person."""

import subprocess
import sys
import threading
from functools import partial

import pytest

from moshpit.flow import autopilot, discovery
from moshpit.gates import approvals
from tests.flow_env import ESTIMATE, _analyst_script, _architect_script
from tests.test_approvals import set_rules
from tests.test_autopilot_discovery import (advance, autonomous, flow, gates, gave_up, nothing_on_its_way, quiet,  # noqa: F401
                                            step, switch_on, talk)
from tests.waiting import hold_open


def again(first):
    """A crew script that also answers the note of a rejected gate."""
    async def script(client, text, tools):
        if "sent Discovery back" in text:
            await tools.discovery_ready("fixed")
        else:
            await first(client, text, tools)

    return script


def notes(f):
    return sum(1 for role, text in f.script.calls if role == "analyst" and "sent Discovery back" in text)


def gate_of_round(f):
    f.until(lambda: f.get("/discovery").json()["stage"] == "ready", "ready")
    quiet(f)
    advance(f)
    return f.until(lambda: f.approvals("phase"), "gate")[0]["id"]


def lead_rejects(f, aid=None, note="Too wide"):
    aid = aid or gate_of_round(f)
    engine = f.c.app.state.runs.gate
    engine.flow = f.c.app.state.flow  # as the app wires it: a lead decision has the same effects as a person's
    lead = f.sql("SELECT id FROM agent WHERE role_id = 'lead'")[0]["id"]
    f.c.portal.call(partial(engine.decide, aid, "reject", note, lead, project_id="demo"))


def count(f, phase="discovery"):
    with f.c.app.state.flow.conn() as c:
        return approvals.lead_rejects(c, "demo", phase)[0]


@pytest.fixture
def crew(flow, monkeypatch):
    flow.script.on.update({"analyst": again(_analyst_script), "architect": again(_architect_script)})
    autonomous(flow)
    switch_on(monkeypatch)
    talk(flow)
    return flow


def limit(f, note="Too wide"):
    for n in (1, 2):
        lead_rejects(f, note=note)
        assert count(f) == n
        f.until(lambda: notes(f) == n, "the crew got the note")
    lead_rejects(f, note=note)
    f.until(lambda: gave_up(f), "gave up")


def test_a_long_last_word_of_the_lead_is_cut_between_words(crew):
    f = crew
    limit(f, "narrower " * 80)
    reason = gave_up(f)[0]
    assert len(reason) <= 300 and reason.endswith("narrower (cut)")


def test_the_third_reject_in_a_row_ends_the_rounds(crew):
    f = crew
    limit(f)
    quiet(f)
    assert "that was the last round. The lead's last words: Too wide" in gave_up(f)[0]
    card = f.get("/next").json()["action"]
    assert card["title"] == "moshpit stopped trying" and "last words: Too wide" in card["detail"]
    advance(f)
    assert len(gave_up(f)) == 1 and "3 times" in gave_up(f)[0] and "last round" in gave_up(f)[0]
    assert notes(f) == 2 and len(gates(f)) == 3 and count(f, "design") == 0
    card = f.get("/next").json()["action"]
    assert card["title"] == "moshpit stopped trying" and "3 times" in card["detail"]
    f.until(lambda: any("3 times" in t for r, t in f.script.calls if r == "lead"), "lead told")
    # something written in Discovery does not end this give-up: only a person does
    flow = f.c.app.state.flow
    with flow.conn() as c:
        discovery.write_estimate(c, flow.bus, flow.project(c, "demo"), ESTIMATE, actor_type="agent", actor_id="A-02")
    step(f)
    assert len(gave_up(f)) == 1 and len(gates(f)) == 3


def test_a_persons_send_back_starts_the_count_again(crew):
    f = crew
    limit(f)
    f.ok(f.post("/discovery/send-back", {"note": "Keep it small"}), 201)
    assert count(f) == 0
    assert gate_of_round(f) and len(gates(f)) == 4


def test_a_person_may_still_sign_and_is_not_overruled(crew):
    f = crew
    limit(f)
    f.ok(f.post("/discovery/sign"), 201)
    step(f)
    assert len(gave_up(f)) == 1 and [g["status"] for g in gates(f)].count("open") == 1


def test_a_persons_no_does_not_count(crew):
    f = crew
    lead_rejects(f)
    f.until(lambda: notes(f) == 1, "note")
    f.ok(f.decide(gate_of_round(f), "reject", note="No"))
    assert count(f) == 0


@pytest.mark.parametrize("off", ["switch off", "supervised"])
def test_without_the_flow_every_reject_starts_a_round(flow, monkeypatch, off):
    f = flow
    f.script.on.update({"analyst": again(_analyst_script), "architect": again(_architect_script)})
    with f.c.app.state.flow.conn() as c:  # the lead decides the gate in both cases
        set_rules(c, "demo", ("phase", "lead", None, None), autonomy="supervised" if off == "supervised" else "autonomous")
        c.commit()
    if off == "supervised":
        switch_on(monkeypatch)
    else:
        monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", False)
    talk(f)
    for n in (1, 2, 3):
        if not f.approvals("phase"):
            f.until(lambda: f.get("/discovery").json()["stage"] == "ready", "ready")
            quiet(f)
            if not f.approvals("phase"):
                f.ok(f.post("/discovery/sign"), 201)
        lead_rejects(f, f.approvals("phase")[0]["id"])
        f.until(lambda: notes(f) == n, "the crew got the note")
    assert gave_up(f) == []


@pytest.mark.parametrize("who,said", [("lead", "The lead agent"), ("person rejects", "The human"),
                                      ("person sends back", "The human")])
def test_the_crew_is_told_who_sent_discovery_back(crew, who, said):
    f = crew
    if who == "lead":
        lead_rejects(f)
    elif who == "person rejects":
        f.ok(f.decide(gate_of_round(f), "reject", note="Too wide"))
    else:
        f.ok(f.post("/discovery/send-back", {"note": "Too wide"}), 201)
    f.until(lambda: notes(f) == 1, "the crew got the note")
    text = next(t for r, t in f.script.calls if r == "analyst" and "sent Discovery back" in t)
    assert text.startswith(f"{said} sent Discovery back to fix. Note: Too wide")


def test_after_the_limit_a_supervised_project_does_not_say_the_crew_works(crew):
    f = crew
    limit(f)
    quiet(f)
    f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "supervised"}))
    card = f.get("/next").json()["action"]
    assert card["title"] == "moshpit stopped trying" and "3 times" in card["detail"]


def test_after_the_limit_a_new_sign_goes_to_the_person(crew):
    f = crew
    limit(f)
    f.ok(f.post("/discovery/messages", {"text": "Keep it small."}), 202)
    f.until(lambda: f.get("/discovery").json()["stage"] in ("working", "ready"), "crew at work")
    nothing_on_its_way(f)
    with f.c.app.state.flow.conn() as c:  # ready again, with a ready verdict
        flow = f.c.app.state.flow
        discovery.set_state(c, flow.project(c, "demo"), flow.bus, stage="ready", ba_ready=True, architect_ready=True,
                            ba_challenged=True, architect_challenged=True, verdict={"best": True, "summary": "ok"})
    f.ok(f.post("/discovery/sign"), 201)
    gate = f.approvals("phase")[0]
    assert gate["mode"] == "human" and "3 times" in gate["payload"]["human_reason"]


def test_an_outside_agents_reject_does_not_count_and_is_named(crew):
    f = crew
    aid = gate_of_round(f)
    service = f.c.app.state.flow

    def decide():
        with service.conn() as c:
            approvals.decide(c, service.bus, "demo", aid, "reject", decider_kind="mcp", decider_id="helper",
                             reason="Too wide", effects=partial(service.after_decision, c))

    f.c.portal.call(decide)
    f.until(lambda: notes(f) == 1, "the crew got the note")
    assert count(f) == 0
    assert next(t for r, t in f.script.calls if r == "analyst" and "sent Discovery back" in t).startswith(
        "Po agent helper sent Discovery back")


def test_a_crew_at_work_is_said_to_work_after_the_limit(crew):
    f = crew
    limit(f)
    quiet(f)
    f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "supervised"}))
    release = threading.Event()

    async def held(client, text, tools):
        await hold_open(release)

    f.script.on["analyst"] = held
    f.ok(f.post("/discovery/messages", {"text": "Keep it small.", "to": "analyst"}), 202)
    f.until(lambda: f.c.app.state.runs.role_busy("demo", "analyst"), "busy")
    try:
        assert f.get("/next").json()["action"]["title"] != "moshpit stopped trying"
    finally:
        release.set()


def test_another_give_up_is_not_shown_to_a_supervised_project(crew):
    f = crew
    quiet(f)
    for gate in f.approvals("phase"):
        f.ok(f.decide(gate["id"], "withdraw"))
    f.c.portal.call(autopilot.give_up, f.c.app.state.flow, "demo", "discovery_gate", "the crew is quiet", 0)
    with f.c.app.state.flow.conn() as c:
        discovery.set_state(c, f.c.app.state.flow.project(c, "demo"), f.c.app.state.flow.bus, stage="working")
    f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "supervised"}))
    assert f.get("/next").json()["action"]["title"] != "moshpit stopped trying"


@pytest.mark.parametrize("first", ["moshpit.digest", "moshpit.gates.approvals", "moshpit.flow.autopilot"])
def test_each_of_the_modules_that_import_each_other_can_be_imported_first(first):
    r = subprocess.run([sys.executable, "-c", f"import {first}"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
