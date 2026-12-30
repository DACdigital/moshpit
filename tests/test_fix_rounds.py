"""A "not yet" verdict opens a fix round; who may sign without a ready verdict.

Real app, fake SDK client, scripted agents. No network.
"""

import asyncio
import json
import threading
from functools import partial

import pytest

from moshpit import privacy
from moshpit.flow import autopilot
from moshpit.flow.gitio import REPO_LOCK
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from moshpit.runs.manager import RunError
from tests.flow_env import ARCH, BRIEF, _analyst_script, _architect_script, make_api
from tests.test_autopilot_discovery import estimate_file


@pytest.fixture
def flow(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        yield f


def fixing(script):
    """The role also answers the fix round: it marks its document ready again."""
    async def fn(client, text, tools):
        if "Fix round" in text and "lead says not yet" in text:
            await tools.discovery_ready("fixed")
        else:
            await script(client, text, tools)
    return fn


def lead_says(*answers, summary="Scope is too wide."):
    left = list(answers)

    async def fn(client, text, tools):
        if "Discovery verdict" in text:
            await tools.verdict_write(left.pop(0), summary, ["No metric yet"])
    return fn


def start(f, lead, autonomous=False, answers_fixes=True):
    if autonomous:
        f.ok(f.c.put(f.p + "/autonomy", json={"autonomy": "autonomous"}))
    wrap = fixing if answers_fixes else (lambda script: script)
    f.script.on.update({"analyst": wrap(_analyst_script), "architect": wrap(_architect_script), "lead": lead})
    f.ok(f.post("/discovery/messages", {"text": "go"}), 202)


def disc(f):
    return f.get("/discovery").json()


def lead_calls(f):
    return [t for role, t in f.script.calls if role == "lead" and "Discovery verdict" in t]


def rounds(f):
    return f.sql("SELECT detail FROM audit_event WHERE action = 'opened fix round' ORDER BY rowid")


def fill_docs(f):
    for k, v in {**BRIEF, **ARCH}.items():
        f.ok(f.c.put(f.p + f"/discovery/sections/{k}", json={"text": v, "complete": True}))


def set_verdict_stage(f):
    f.get("/discovery")  # makes the row
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE discovery SET stage = 'verdict', ba_ready = 1, architect_ready = 1, ba_challenged = 1,"
                  " architect_challenged = 1 WHERE project_id = 'demo'")
        c.commit()


def verdict(f, best=False, summary="Scope is too wide."):
    return f.c.portal.call(f.c.app.state.flow.verdict_write, "demo", "A-lead", best, summary, [])


def test_not_yet_opens_a_fix_round_and_the_lead_judges_again(flow):
    f = flow
    start(f, lead_says(False, True), autonomous=True)
    f.until(lambda: f.approvals("phase"), "gate after the second verdict")
    assert len(lead_calls(f)) == 2 and len(rounds(f)) == 1
    notes = [(role, t) for role, t in f.script.calls if "Fix round 1" in t and "lead says not yet" in t]
    assert sorted(role for role, _ in notes) == ["analyst", "architect"]
    assert all("Scope is too wide." in t and "No metric yet" in t for _, t in notes)
    d = disc(f)
    assert d["stage"] == "ready" and d["verdict"]["best"] is True
    gate = f.approvals("phase")[0]
    assert gate["mode"] == "lead" and not gate["payload"].get("override")


def test_the_stage_line_names_the_fix_round_and_who_works(flow):
    f = flow
    start(f, lead_says(False), answers_fixes=False)  # nobody re-marks ready
    f.until(lambda: rounds(f), "a fix round")
    assert disc(f)["stage"] == "working"
    assert disc(f)["next"]["text"] == "Fix round 1: Analyst and architect working"


def gave_up(f):
    return [r["detail"] for r in f.sql("SELECT detail FROM audit_event WHERE action = 'autopilot gave up'")]


@pytest.mark.parametrize("switch", [False, True], ids=["switch off", "switch on"])
def test_the_third_not_yet_stops_and_waits_for_the_person(flow, monkeypatch, switch):
    f = flow
    monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", switch)
    start(f, lead_says(False, False, False), autonomous=True)
    f.until(lambda: len(lead_calls(f)) == 3 and disc(f)["stage"] == "ready", "three verdicts")
    assert len(rounds(f)) == 2 and not f.approvals("phase")
    assert disc(f)["next"]["text"] == "Waiting for you: Send back or Sign"
    action = f.get("/next").json()["action"]
    assert action["kind"] == "send_back" and "Scope is too wide." in action["detail"]
    if switch:
        mgr = f.c.app.state.runs
        f.until(lambda: not any(mgr.role_busy("demo", r) for r in ("analyst", "architect", "lead")), "crew idle")
        f.c.portal.call(autopilot.advance, f.c.app.state.flow, "demo")
        assert "verdict is not yet: Scope is too wide" in gave_up(f)[0]
        action = f.get("/next").json()["action"]
        assert action["kind"] == "send_back" and "moshpit stopped and waits for you." in action["detail"]
        assert "Scope is too wide." in action["detail"]
        estimate_file(f).unlink()
        assert "Also: there is no estimate." in f.get("/next").json()["action"]["detail"]
    f.ok(f.post("/discovery/send-back", {"note": "Cut it"}), 201)
    assert disc(f)["next"]["text"] == "Analyst and architect working"  # the count starts again


def test_the_note_is_scrubbed_and_capped(flow):
    f = flow
    home = f"/home/{privacy.os_user()}/x "
    start(f, lead_says(False, True, summary=home + "y" * 4000))
    f.until(lambda: rounds(f) and disc(f)["stage"] == "ready", "second verdict")
    note = rounds(f)[0]["detail"]
    assert home not in note and "~/x" in note and len(note) < 2200
    assert not any(home in t for role, t in f.script.calls if role != "lead")


def test_a_verdict_that_arrives_twice_opens_one_round(flow):
    f = flow
    fill_docs(f)
    set_verdict_stage(f)
    results: list = []

    def send():
        try:
            results.append(verdict(f))
        except GateError as e:
            results.append(e.code)

    threads = [threading.Thread(target=send) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert results.count("NO_VERDICT_WANTED") == 1 and len(rounds(f)) == 1


def test_a_failed_write_opens_no_round(flow):
    f = flow
    fill_docs(f)
    set_verdict_stage(f)
    (f.repo / ".git" / "index.lock").write_text("")
    with pytest.raises(GateError):
        verdict(f)
    assert not rounds(f) and disc(f)["stage"] == "verdict" and disc(f)["verdict"] is None
    (f.repo / ".git" / "index.lock").unlink()
    verdict(f)
    assert len(rounds(f)) == 1 and disc(f)["stage"] == "working"


def test_not_yet_with_an_open_sign_gate_shows_on_it_and_opens_no_round(flow):
    f = flow
    fill_docs(f)
    gate = f.ok(f.post("/discovery/sign"), 201)["approval"]
    set_verdict_stage(f)
    verdict(f)
    a = f.approvals("phase")[0]
    assert a["id"] == gate["id"] and a["payload"]["verdict"]["summary"] == "Scope is too wide."
    assert a["payload"]["override_reason"] == "the last verdict is not yet"
    assert not rounds(f) and disc(f)["stage"] == "ready"


def test_a_sign_without_a_ready_verdict_is_an_override_for_the_person_only(flow):
    f = flow
    f.ok(f.c.put(f.p + "/autonomy", json={"autonomy": "autonomous"}))
    fill_docs(f)
    a = f.ok(f.post("/discovery/sign"), 201)["approval"]
    assert a["mode"] == "human" and a["payload"]["override"] is True
    assert a["payload"]["override_reason"] == "no verdict yet"
    row = f.sql("SELECT detail FROM audit_event WHERE action = 'raised override sign gate'")
    assert len(row) == 1 and "no verdict yet" in row[0]["detail"]


def test_the_lead_cannot_approve_a_gate_left_from_before_a_send_back(flow):
    f = flow
    start(f, lead_says(True), autonomous=True)
    gate = f.until(lambda: f.approvals("phase"), "gate")[0]
    assert gate["mode"] == "lead"
    f.script.on.update({"analyst": _analyst_script, "architect": _architect_script})
    f.ok(f.post("/discovery/send-back", {"note": "Cut it"}), 201)
    engine = f.c.app.state.runs.gate
    lead_id = f.sql("SELECT id FROM agent WHERE role_id = 'lead'")[0]["id"]
    with pytest.raises(GateError) as e:
        f.c.portal.call(partial(engine.decide, gate["id"], "approve", "fine", lead_id, project_id="demo"))
    assert e.value.code == "HUMAN_ONLY"  # the send back marked the gate as an override
    assert f.phase()["discovery"] != "done" and f.approvals("phase")
    set_verdict_stage(f)
    verdict(f)  # a "not yet" while that gate is still open hands it to the person
    assert f.approvals("phase")[0]["mode"] == "human"


def test_a_rejection_by_the_lead_does_not_restart_the_round_count(flow):
    f = flow
    start(f, lead_says(False, True), autonomous=True)
    gate = f.until(lambda: f.approvals("phase"), "gate after the second verdict")[0]
    f.script.on.update({"analyst": _analyst_script, "architect": _architect_script})
    engine = f.c.app.state.runs.gate
    lead_id = f.sql("SELECT id FROM agent WHERE role_id = 'lead'")[0]["id"]
    f.c.portal.call(partial(engine.decide, gate["id"], "reject", "Too wide", lead_id, project_id="demo"))
    assert disc(f)["stage"] == "working" and disc(f)["next"]["text"].startswith("Fix round 1:")


def test_a_sign_that_races_a_verdict_sees_it(flow):
    f = flow
    fill_docs(f)
    set_verdict_stage(f)
    signer = threading.Thread(target=lambda: f.post("/discovery/sign"))
    judge = threading.Thread(target=lambda: verdict(f))
    with REPO_LOCK:  # the verdict holds the write lock and waits here for the repo
        judge.start()
        judge.join(timeout=1)
        signer.start()
        signer.join(timeout=1)
    judge.join(timeout=30)
    signer.join(timeout=30)
    assert f.approvals("phase")[0]["payload"]["override_reason"] == "the last verdict is not yet"


def test_a_stuck_project_with_a_gate_still_set_to_the_lead_waits_for_the_person(flow):
    f = flow
    f.ok(f.c.put(f.p + "/autonomy", json={"autonomy": "autonomous"}))
    fill_docs(f)
    f.get("/discovery")
    with f.c.app.state.flow.conn() as c:  # as the old code left it: "not yet", and a gate raised for the lead
        c.execute("UPDATE discovery SET stage = 'ready', verdict = '{\"best\": false, \"summary\": \"No.\"}'"
                  " WHERE project_id = 'demo'")
        approvals.raise_gate(c, f.c.app.state.bus, "demo", "phase", "Sign", payload={"phase_id": "discovery"})
    assert f.approvals("phase")[0]["mode"] == "lead"
    assert disc(f)["next"]["text"] == "Waiting for you: approve or reject the Discovery gate"


def gate_left_by_a_send_back(f):
    start(f, lead_says(True), autonomous=True, answers_fixes=False)
    f.until(lambda: f.approvals("phase"), "gate")
    f.ok(f.post("/discovery/send-back", {"note": "Cut it"}), 201)


def gate_from_the_old_code(f, stage="ready", verdict_json='{"best": false, "summary": "No."}'):
    f.ok(f.c.put(f.p + "/autonomy", json={"autonomy": "autonomous"}))
    fill_docs(f)
    f.get("/discovery")
    with f.c.app.state.flow.conn() as c:  # no override mark: the old code wrote none
        c.execute("UPDATE discovery SET stage = ?, verdict = ? WHERE project_id = 'demo'", (stage, verdict_json))
        approvals.raise_gate(c, f.c.app.state.bus, "demo", "phase", "Sign", payload={"phase_id": "discovery"})


def test_the_lead_cannot_approve_an_unmarked_gate_without_a_ready_verdict(flow):
    f = flow
    start(f, lead_says(True), autonomous=True)
    gate = f.until(lambda: f.approvals("phase"), "gate")[0]
    with f.c.app.state.flow.conn() as c:  # the old code could leave a "not yet" behind a gate of the lead
        c.execute("""UPDATE discovery SET verdict = '{"best": false, "summary": "No."}'""")
        c.commit()
    lead_id = f.sql("SELECT id FROM agent WHERE role_id = 'lead'")[0]["id"]
    with pytest.raises(GateError) as e:
        f.c.portal.call(partial(f.c.app.state.runs.gate.decide, gate["id"], "approve", "fine", lead_id, project_id="demo"))
    assert e.value.code == "NOT_READY" and f.approvals("phase")


def old_gate_before_any_verdict(f):
    gate_from_the_old_code(f, stage="not_started", verdict_json=None)


@pytest.mark.parametrize("left_open", [gate_left_by_a_send_back, gate_from_the_old_code, old_gate_before_any_verdict])
def test_a_person_signing_a_gate_left_open_without_a_ready_verdict_is_marked(flow, left_open):
    f = flow
    left_open(f)
    if disc(f)["stage"] != "not_started":
        assert disc(f)["next"]["text"].endswith("Waiting for you: approve or reject the Discovery gate")
    f.ok(f.decide(f.approvals("phase")[0]["id"]))
    gate = f.approvals("phase", status="approved")[0]
    assert gate["payload"]["override"] is True and gate["payload"]["override_reason"]
    assert len(f.sql("SELECT 1 FROM audit_event WHERE action LIKE '%override sign gate'")) == 1  # marked once


def test_send_back_marks_the_open_gate_before_anybody_decides(flow):
    f = flow
    gate_left_by_a_send_back(f)
    a = f.approvals("phase")[0]
    assert a["mode"] == "human" and a["payload"]["override_reason"] == "no verdict yet"
    assert a["payload"]["verdict"] is None
    assert f.sql("SELECT 1 FROM audit_event WHERE action = 'marked override sign gate'")


def test_a_refused_start_does_not_stop_the_note_to_the_other_role(flow, monkeypatch):
    f = flow
    fill_docs(f)
    set_verdict_stage(f)
    mgr, service = f.c.app.state.runs, f.c.app.state.flow
    started = []

    async def start_run(pid, agent_id, prompt, **kw):
        if not started:
            started.append("refused")
            # a non-stops code: a stop or a pause holds the whole notice for the resume instead, and
            # test_discovery_send_back.py proves that replay; this fake keeps the test on the kept-row path
            raise RunError(409, "TASK_BUSY", "the task already has a run")
        started.append(prompt)
        return {"id": "r-2"}

    monkeypatch.setattr(mgr, "start_phase_run", start_run)

    async def judge():
        await service.verdict_write("demo", "A-lead", False, "Scope is too wide.", [])
        async with asyncio.timeout(20):
            while len(started) < 2:
                await asyncio.sleep(0.01)

    f.c.portal.call(judge)
    assert "Fix round 1 of" in started[1]  # the architect got the note
    rows = f.sql("SELECT object_id, detail FROM audit_event WHERE action = 'fix note not delivered'")
    assert [r["object_id"] for r in rows] == ["analyst"]
    detail = json.loads(rows[0]["detail"])
    assert "the task already has a run" in detail["reason"] and "tries" not in detail  # refused at once: why, not how often


def test_a_fix_note_that_cannot_be_delivered_waits_for_the_person(flow, monkeypatch):
    f = flow
    mgr, service = f.c.app.state.runs, f.c.app.state.flow
    send = mgr.send_message

    async def seat_paused(pid, run_id, text, **kw):
        if "lead says not yet" in text:
            raise RunError(409, "SEAT_PAUSED", "paused")
        return await send(pid, run_id, text, **kw)

    monkeypatch.setattr(mgr, "send_message", seat_paused)
    service.max_tries, service.poll_s = 10, 0.01
    start(f, lead_says(False))
    f.until(lambda: len(f.sql("SELECT 1 FROM audit_event WHERE action = 'fix note not delivered'")) == 2, "both rows")
    by = f.sql("SELECT actor_type, actor_id FROM audit_event WHERE action = 'fix note not delivered'")[0]
    assert by == {"actor_type": "moshpit", "actor_id": "moshpit"}
    detail = json.loads(f.sql("SELECT detail FROM audit_event WHERE action = 'fix note not delivered'")[0]["detail"])
    assert detail["round"] == 1 and detail["tries"] == 10  # the row still names the round and the tries
    assert detail["kind"] == "fix round" and "The lead says not yet" in detail["text"]  # and keeps the note itself
    assert disc(f)["next"]["text"] == ("Fix round 1: Stuck: the analyst and architect did not get the note. "
                                       "Waiting for you: Send back or Sign")
    monkeypatch.setattr(mgr, "send_message", send)
    f.ok(f.post("/discovery/send-back", {"note": "again"}), 201)
    assert disc(f)["next"]["text"] == "Analyst and architect working"


def test_a_rejection_by_the_person_restarts_the_round_count(flow):
    f = flow
    start(f, lead_says(False, False, True, False))
    f.until(lambda: len(lead_calls(f)) == 3 and disc(f)["stage"] == "ready", "two rounds and a ready verdict")
    a = f.ok(f.post("/discovery/sign"), 201)["approval"]
    f.ok(f.decide(a["id"], "reject", note="Too big"))
    f.script.on.update({"analyst": _analyst_script, "architect": _architect_script})
    set_verdict_stage(f)
    verdict(f)
    assert disc(f)["next"]["text"].startswith("Fix round 1:")


def test_the_home_card_cuts_a_long_summary(flow):
    f = flow
    fill_docs(f)
    set_verdict_stage(f)
    f.ok(f.post("/discovery/sign"), 201)  # an open gate: the "not yet" opens no round
    verdict(f, summary="y" * 4000)
    with f.c.app.state.flow.conn() as c:
        c.execute("DELETE FROM approval")
        c.commit()
    action = f.get("/next").json()["action"]
    assert action["kind"] == "send_back" and "y" * 300 in action["detail"] and "y" * 301 not in action["detail"]


def test_a_project_stuck_on_not_yet_waits_and_nothing_starts(flow):
    f = flow
    fill_docs(f)
    f.get("/discovery")
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE discovery SET stage = 'ready', verdict = '{\"best\": false, \"summary\": \"No.\"}'"
                  " WHERE project_id = 'demo'")
        c.commit()
    assert disc(f)["next"]["text"] == "Waiting for you: Send back or Sign"
    action = f.get("/next").json()["action"]
    assert action["kind"] == "send_back" and "No." in action["detail"]
    assert not f.script.calls and not rounds(f)
