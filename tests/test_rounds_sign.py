"""The signature of a milestone round: who may give it, what it writes, and what happens when it is not given."""

import asyncio
import contextlib
import json
import threading

import pytest

from moshpit import db
from moshpit.flow import discovery
from moshpit.gates import approvals
from moshpit.gates.autonomy import set_autonomy
from moshpit.gates.errors import GateError
from moshpit.runs.manager import RunError
from tests.test_flow import build_flow  # noqa: F401
from tests.test_lead_proposals import PLAIN
from tests.test_rounds import ARCH_CHANGE, CHANGE, round_, rounds, start, started, to_architect, write  # noqa: F401
from tests.test_plan_kept_now import set_slots
from tests.test_rounds_faults import database, login_expires, stop_run
from tests.waiting import WAIT_S, until

LEAD = "A-01"


def autonomous(f):
    with f.service.conn() as c:
        set_autonomy(c, f.service.bus, "demo", "autonomous", actor_id="alex")


def card(f, brief=None, arch=None, **over):
    """A round up to its signature; the open approval of it."""
    to_architect(f, **({} if brief is None else {"sections": brief}), **over)
    write(f, "architect", sections=arch or {})
    [a] = f.approvals("proposal")
    return a


def lead(f, aid, outcome="approve", **kw):
    return f.c.portal.call(lambda: f.c.app.state.gate_client.decide(aid, outcome, "small", LEAD, project_id="demo", **kw))


def texts(f) -> dict:
    return {k: v for d in discovery.DOCS for k, v in discovery.read_sections(f.repo, d).items()}


def status(f):
    return rounds(f)[-1]["status"]


def test_the_card_shows_the_old_and_the_new_text_of_each_changed_section(round_):
    f = round_
    a = card(f, arch=ARCH_CHANGE["sections"])
    shown = a["payload"]["changes"]
    for part in ("A CSV download.", "Phase 1: add(a, b) only.", "Phase 2: CSV export.", "ADR-01: pure function.",
                 "ADR-02", "Changes who may see or change data: no"):
        assert part in shown, part
    assert (a["mode"], a["status"]) == ("human", "open")


@pytest.mark.parametrize("section", ["goal", "metric", "owner", "users", "out_of_scope", "costs"])
def test_a_change_of_a_protected_section_is_a_persons(round_, section):
    f = round_
    autonomous(f)
    new = {section: "Something else entirely."}
    a = card(f, arch=new) if section == "costs" else card(f, brief=new)
    assert a["mode"] == "human"
    with pytest.raises(GateError) as e:
        lead(f, a["id"], inside_scope=True)
    assert e.value.code == "HUMAN_ONLY"


@pytest.mark.parametrize("over, mode", [
    ({"data_access": False}, "lead"), ({"data_access": True}, "human"), ({"data_access": None}, "human"),
    ({"sections": {"scope": "A paid export."}}, "human"), ({"delivers": "Export for $5."}, "human"),
], ids=["no", "yes", "not known", "money in a section", "money in what is delivered"])
def test_who_signs_a_small_round_of_an_autonomous_project(round_, over, mode):
    f = round_
    autonomous(f)
    assert card(f, **over)["mode"] == mode


def test_a_supervised_project_asks_the_person(round_):
    assert card(round_)["mode"] == "human"


def test_the_lead_signs_a_small_round_and_the_texts_are_written(round_):
    f = round_
    autonomous(f)
    a = card(f)
    assert "Scope" in a["payload"]["changes"]  # a word that sends another proposal to a person
    before = texts(f)
    lead(f, a["id"], inside_scope=True)
    until(lambda: status(f) == "plan", "signed")
    assert texts(f) == {**before, **CHANGE["sections"]}


def test_the_lead_says_outside_the_scope_and_the_person_decides(round_):
    f = round_
    autonomous(f)
    a = card(f)
    with pytest.raises(GateError) as e:
        lead(f, a["id"], inside_scope=False)
    assert e.value.code == "GOES_TO_A_PERSON"
    lead(f, a["id"], inside_scope=False, to_person=True)
    assert f.approvals("proposal")[0]["mode"] == "human"


def test_a_proposal_cannot_say_of_itself_that_it_signs_a_round(round_):
    f = round_
    autonomous(f)
    with f.service.conn() as c:
        a = approvals.raise_gate(c, f.service.bus, "demo", "proposal", "Change", role="advisor", payload={
            **PLAIN, "title": "Widen the scope", "milestone_round": {"number": 1, "lead_may": True}}).approval
    assert "milestone_round" not in a["payload"]
    with pytest.raises(GateError) as e:
        lead(f, a["id"], inside_scope=True)
    assert e.value.code == "GOES_TO_A_PERSON"


@pytest.mark.parametrize("screens, then", [(False, "plan"), (True, "design")])
def test_a_person_signs(round_, screens, then):
    f = round_
    a = card(f, screens_change=screens)
    f.ok(f.decide(a["id"]))
    until(lambda: status(f) == then, "signed")
    assert texts(f)["scope"] == CHANGE["sections"]["scope"]


def test_a_round_that_changes_no_section_is_signed_all_the_same(round_):
    f = round_
    before = texts(f)
    a = card(f, brief={})
    assert "No section" in a["payload"]["changes"]
    f.ok(f.decide(a["id"]))
    until(lambda: status(f) == "plan", "signed")
    assert texts(f) == before


def test_a_rejected_round_goes_back_to_the_analyst_with_the_note(round_):
    f = round_
    a = card(f)
    before = texts(f)
    f.ok(f.decide(a["id"], "reject", note="Only the names."))
    until(lambda: any("Only the names." in t for t in f.crew.told["analyst"]), "analyst told")
    assert status(f) == "questions" and texts(f) == before
    with pytest.raises(GateError) as e:  # the architect waits for the analyst's new proposal
        write(f, "architect", sections={})
    assert e.value.code == "NO_ROUND"
    write(f, "analyst", **{**CHANGE, "delivers": "Names only."})
    until(lambda: any("Names only." in t for t in f.crew.told["architect"]), "architect told")
    write(f, "architect", sections={})
    [again] = f.approvals("proposal")
    assert again["id"] != a["id"] and "Names only." in again["payload"]["changes"]


def test_a_withdrawn_round_is_dropped(round_):
    f = round_
    a = card(f)
    f.ok(f.decide(a["id"], "withdraw"))
    assert status(f) == "dropped" and why_ended(f, "dropped milestone round") == ["the signature was withdrawn"]
    assert f.approvals("proposal") == []


def test_a_section_changed_before_the_signature_writes_nothing_and_goes_back(round_):
    f = round_
    a = card(f)
    f.ok(f.c.put(f.p + "/discovery/sections/scope", json={"text": "Changed by a person."}))
    f.ok(f.decide(a["id"]))
    until(lambda: status(f) == "questions", "sent back")
    assert texts(f)["scope"] == "Changed by a person."
    until(lambda: any("not written" in t for t in f.crew.told["analyst"]), "analyst told")
    assert "not written" in why_ended(f, "sent back milestone round")[0]


def test_the_lead_changes_nothing_for_a_signed_round(round_):
    f = round_
    a = card(f)
    f.ok(f.decide(a["id"]))
    until(lambda: status(f) == "plan", "signed")
    for call in (lambda: f.service.brief_amend("demo", LEAD, a["id"], "goal", "New goal."),
                 lambda: f.service.proposal_applied("demo", LEAD, a["id"], "done"),
                 lambda: f.service.replan("demo", LEAD, a["id"], "plan it")):
        with pytest.raises(GateError) as e:
            f.c.portal.call(call)
        assert e.value.code == "CARD", e.value.message


def ended(f, run_id):
    """The run is over by itself: its agent may be started again."""
    mgr = f.service.get_mgr()
    f.c.portal.call(mgr.close, mgr.live[("demo", run_id)])
    until(lambda: ("demo", run_id) not in mgr.live, "ended")


def test_a_rejected_round_whose_analyst_is_gone_starts_a_new_one(round_):
    f = round_
    a = card(f)
    old = rounds(f)[0]["analyst_run"]
    ended(f, old)
    f.ok(f.decide(a["id"], "reject", note="Only the names."))
    until(lambda: any("Only the names." in t for t in f.crew.told["analyst"]), "a new analyst told")
    assert f.crew.tools["analyst"].lv.run_id != old
    write(f, "analyst", **{**CHANGE, "delivers": "Names only."})
    assert (status(f), rounds(f)[0]["delivers"]) == ("questions", "Names only.")


def test_a_rejected_round_whose_new_analyst_cannot_sign_in_is_dropped_and_the_milestone_starts_again(round_, monkeypatch):
    f = round_
    a = card(f)
    ended(f, rounds(f)[0]["analyst_run"])
    login_expires(f, monkeypatch)  # the run is written as failed, nothing is raised
    f.ok(f.decide(a["id"], "reject", note="Only the names."))
    until(lambda: status(f) == "dropped", "dropped")
    assert why_ended(f, "dropped milestone round")[0].startswith("no analyst could start") and not kept_notes(f)
    f.service.get_mgr().auth_check = False  # signed in again
    start(f)
    assert [r["status"] for r in rounds(f)] == ["dropped", "questions"]


def kept_notes(f):
    return f.sql("SELECT args FROM held_step WHERE step = 'round_note'")


def told(f, text):
    return any(text in t for t in f.crew.told["analyst"])


def test_a_rejected_round_waits_while_dispatch_is_paused_and_goes_on_after_it(round_):
    f = round_
    a = card(f)
    ended(f, rounds(f)[0]["analyst_run"])
    f.ok(f.post("/build/dispatcher/pause", {"reason": "wait"}))
    f.ok(f.decide(a["id"], "reject", note="Only the names."))
    until(lambda: status(f) == "questions" and kept_notes(f), "the note is kept")
    assert not told(f, "Only the names.")
    f.ok(f.post("/build/dispatcher/resume", {"reason": "go on"}))
    until(lambda: told(f, "Only the names."), "a new analyst told")
    until(lambda: not kept_notes(f), "the note is with the analyst")
    assert status(f) == "questions"


def test_a_rejected_round_whose_analyst_a_person_stopped_keeps_the_note(round_):
    f = round_
    a = card(f)
    stop_run(f, rounds(f)[0]["analyst_run"])  # the agent waits for a person: the start is refused for now
    f.ok(f.decide(a["id"], "reject", note="Only the names."))
    until(lambda: kept_notes(f), "the note is kept")
    f.c.portal.call(f.service.on_run_end)  # another run ends: tried again, still held
    assert status(f) == "questions" and len(kept_notes(f)) == 1 and "Only the names." in kept_notes(f)[0]["args"]


def test_a_rejected_round_reaches_an_analyst_whose_seat_was_paused(round_):
    f = round_
    a = card(f)
    seats = f.c.app.state.runs.seats
    seats["default"] = {"windows": {}, "paused_until": "2999-01-01T00:00:00+00:00"}
    f.ok(f.decide(a["id"], "reject", note="Only the names."))
    until(lambda: status(f) == "questions" and kept_notes(f), "the note is kept")
    assert not told(f, "Only the names.")
    seats["default"] = {"windows": {}, "paused_until": None}
    f.c.portal.call(f.service.deliver_all_planner_notes)  # what the run manager calls when a seat resumes
    until(lambda: told(f, "Only the names."), "analyst told")
    assert not kept_notes(f)


def test_a_round_rejected_during_a_handoff_reaches_the_analyst_that_takes_over(round_):
    f = round_
    a = card(f)
    mgr = f.service.get_mgr()
    old = rounds(f)[0]["analyst_run"]
    asked, go = threading.Event(), threading.Event()

    async def analyst(client, text, tools):
        f.crew.told["analyst"].append(text)
        f.crew.tools["analyst"] = tools
        if tools.lv.run_id == old and not asked.is_set():
            asked.set()
            while not go.is_set():  # the old run is still writing its handoff note
                await asyncio.sleep(0.01)
            await tools.handoff("goal: x. done: the proposal. next: wait for the signature.")

    f.script.on["analyst"] = analyst
    f.c.portal.call(mgr.request_handoff, "demo", old)
    assert asked.wait(WAIT_S)
    f.ok(f.decide(a["id"], "reject", note="Only the names."))
    until(lambda: status(f) == "questions", "sent back")
    go.set()
    until(lambda: f.crew.tools["analyst"].lv.run_id != old, "handed off")
    until(lambda: told(f, "Only the names."), "the successor told")
    until(lambda: not kept_notes(f), "the note is with the analyst")
    assert rounds(f)[0]["analyst_run"] == old


def test_a_rejected_round_whose_new_analyst_is_queued_gives_it_the_note(round_):
    f = round_
    a = card(f)
    ended(f, rounds(f)[0]["analyst_run"])
    set_slots(f, 1)  # the architect holds the only one
    f.ok(f.decide(a["id"], "reject", note="Only the names."))
    until(lambda: status(f) == "questions", "sent back")
    assert not told(f, "Only the names.")
    set_slots(f, 5)
    until(lambda: told(f, "Only the names."), "the queued analyst told")


def why_ended(f, action):
    rows = f.sql("SELECT detail FROM audit_event WHERE action = ? ORDER BY id", action)
    return [json.loads(r["detail"])["why"] for r in rows]


def test_a_change_that_gets_no_approval_is_not_kept(round_, monkeypatch):
    f = round_
    to_architect(f)
    real = approvals.raise_gate

    def cut_off(*args, **kw):  # the server stops between the change and its approval
        raise GateError(500, "CUT_OFF", "cut off")

    monkeypatch.setattr(approvals, "raise_gate", cut_off)
    with pytest.raises(GateError) as e:
        write(f, "architect", **ARCH_CHANGE)
    assert e.value.code == "CUT_OFF"
    assert (status(f), rounds(f)[0]["architecture_changes"], f.approvals("proposal")) == ("questions", None, [])
    monkeypatch.setattr(approvals, "raise_gate", real)
    write(f, "architect", **ARCH_CHANGE)
    assert status(f) == "sign" and len(f.approvals("proposal")) == 1


def test_who_signs_reads_the_text_as_it_was_too(round_):
    f = round_
    f.ok(f.c.put(f.p + "/discovery/sections/scope", json={"text": "Phase 1 for $5 a month."}))
    autonomous(f)
    assert card(f)["mode"] == "human"


def test_a_rejected_round_reaches_the_analyst_that_took_over(round_):
    f = round_
    a = card(f)
    mgr = f.service.get_mgr()
    old = rounds(f)[0]["analyst_run"]

    async def analyst(client, text, tools):
        f.crew.told["analyst"].append(text)
        f.crew.tools["analyst"] = tools
        if tools.lv.run_id == old:
            await tools.handoff("goal: x. done: the proposal. next: wait for the signature.")

    f.script.on["analyst"] = analyst
    f.c.portal.call(mgr.request_handoff, "demo", old)
    until(lambda: f.crew.tools["analyst"].lv.run_id != old, "handed off")
    successor = f.crew.tools["analyst"].lv.run_id
    f.ok(f.decide(a["id"], "reject", note="Only the names."))
    until(lambda: any("Only the names." in t for t in f.crew.told["analyst"]), "the successor told")
    assert f.crew.tools["analyst"].lv.run_id == successor and rounds(f)[0]["analyst_run"] == old
    write(f, "analyst", **{**CHANGE, "delivers": "Names only."})
    assert rounds(f)[0]["delivers"] == "Names only."


def behind_a_writer(f, monkeypatch, somebody_else: str, call):
    """`call()` of the service while another writer holds the lock with `somebody_else` not committed yet. That writer
    commits when the call first asks for the lock or writes: a call that read before that has read the old state. All
    of it happens in one step of the loop, so that no run writes in between."""
    connect, other = f.service.conn, []

    def release(sql):
        if other and sql.startswith(("BEGIN IMMEDIATE", "INSERT", "UPDATE")):
            writer = other.pop()
            writer.commit()
            writer.close()

    @contextlib.contextmanager
    def watched():
        with connect() as c:
            c.set_trace_callback(release)
            yield c

    async def go():
        writer = db.connect(database(f))
        db.begin_write(writer)
        writer.execute(somebody_else)
        other.append(writer)
        return await call()

    monkeypatch.setattr(f.service, "conn", watched)
    try:
        got = f.c.portal.call(go)
    finally:
        monkeypatch.setattr(f.service, "conn", connect)
        for writer in other:  # the call never asked for the lock: nobody else may wait for this one
            writer.close()
    assert not other, "the call never asked for the lock"
    return got


def test_a_round_sent_back_waits_for_the_write_lock_before_it_reads_the_round(round_, monkeypatch):
    f = round_
    card(f)
    told = len(f.crew.told["analyst"])
    behind_a_writer(f, monkeypatch, "UPDATE milestone_round SET status = 'dropped'",
                    lambda: f.service.round_sent_back("demo", 1, "Reason: none given"))
    assert (status(f), rounds(f)[0]["delivers"]) == ("dropped", CHANGE["delivers"])
    assert len(f.crew.told["analyst"]) == told


def test_a_signature_waits_for_the_write_lock_before_it_writes_the_texts(round_, monkeypatch):
    f = round_
    a = card(f)
    before = texts(f)
    with f.service.conn() as c:  # approved, and the step after it not done yet
        c.execute("UPDATE approval SET status = 'approved' WHERE id = ?", (a["id"],))
        c.commit()
    behind_a_writer(f, monkeypatch, "UPDATE milestone_round SET status = 'dropped'",
                    lambda: f.service.apply_round("demo"))
    assert status(f) == "dropped" and texts(f) == before


def test_the_reason_of_a_round_sent_back_is_kept_when_the_analyst_cannot_be_told(round_, monkeypatch):
    f = round_
    a = card(f)
    mgr = f.service.get_mgr()
    send, refused_once = mgr.send_message, []

    async def send_message(pid, run_id, text, *args, **kw):
        if "Only the names." in text and not refused_once:
            refused_once.append(run_id)
            raise RunError(409, "RUN_NOT_ACTIVE", "the run is ending")
        return await send(pid, run_id, text, *args, **kw)

    monkeypatch.setattr(mgr, "send_message", send_message)
    f.ok(f.decide(a["id"], "reject", note="Only the names."))
    until(lambda: refused_once, "the analyst could not be told")
    until(lambda: not f.service.background, "the send-back is over")
    assert kept_notes(f) and not told(f, "Only the names.")
    f.c.portal.call(f.service.deliver_all_planner_notes)  # tries what is kept again
    until(lambda: told(f, "Only the names."), "analyst told")
    until(lambda: not kept_notes(f), "the note is with the analyst")
