"""A signed milestone round: the planner plans that milestone only, and what a stopped run or server leaves undone."""

import asyncio
import json
import threading

import pytest

from moshpit.gates.errors import GateError
from moshpit.runs.manager import RunError
from tests.test_flow import build_flow  # noqa: F401
from tests.test_rounds import ARCH_CHANGE, CHANGE, refused, round_, rounds, started, to_architect, write  # noqa: F401
from tests.test_rounds_faults import login_expires
from tests.test_rounds_faults import QUESTION
from tests.test_rounds_sign import behind_a_writer, card, ended, kept_notes, status, told, why_ended
from tests.test_plan_kept_now import milestone, set_slots
from tests.waiting import WAIT_S, hold_open, until


@pytest.fixture
def signing(round_):  # noqa: F811
    f = round_
    f.c.portal.call(f.c.app.state.runs.stop_role, "demo", "planner")  # the first planner's open run
    f.planner = []  # what each planner run was told
    f.tools = []

    async def planner(client, text, tools):
        f.planner.append(text)
        f.tools.append(tools)

    f.script.on["planner"] = planner
    return f


def sign(f, **over):
    a = card(f, **over)
    f.ok(f.decide(a["id"]))


def planning(f, **over):
    sign(f, **over)
    until(lambda: f.planner, "planner told")
    return f.tools[-1]


def milestones(f):
    return {r["id"] for r in f.sql("SELECT id FROM milestone")}


def plan_write(f, tools, *more):
    return f.c.portal.call(lambda: tools.plan_write({"milestones": [*more]}))


def stop(f, role):
    f.c.portal.call(f.c.app.state.runs.stop_role, "demo", role)


def card_title(f):
    return f.ok(f.c.get(f.p + "/next"))["action"]["title"]


def test_the_signature_starts_a_planner_for_the_milestone(signing):
    f = signing
    planning(f)
    told = f.planner[0]
    for part in ("one milestone", f.mid, '"Export"', "A person takes their data out.", "A CSV download.",
                 "Phase 2: CSV export."):
        assert part in told, part
    assert status(f) == "plan"


def test_the_plan_of_the_milestone_closes_the_round(signing):
    f = signing
    tools = planning(f)
    before = milestones(f)
    plan_write(f, tools, milestone(f.mid, name="Export"))
    assert status(f) == "closed"
    assert f.sql("SELECT milestone_id FROM roadmap_item WHERE id = 'R-9'")[0]["milestone_id"] == f.mid
    assert milestones(f) == before


@pytest.mark.parametrize("more", [
    [{"id": "M9", "name": "Other", "items": [{"id": "R-8", "title": "x", "spec": "1. x",
                                              "tasks": [{"title": "x", "owns": ["x.py"]}]}]}],
    [milestone("M1", name="Core")],
], ids=["a new milestone", "another milestone"])
def test_the_planner_writes_no_other_milestone(signing, more):
    f = signing
    tools = planning(f)
    refused(lambda: plan_write(f, tools, milestone(f.mid, name="Export", item="R-7"), *more), "OUT_OF_SCOPE")
    assert status(f) == "plan"


def test_a_plan_that_leaves_the_milestone_empty_does_not_close_the_round(signing):
    f = signing
    tools = planning(f)
    plan_write(f, tools)
    assert status(f) == "plan"


def test_screens_that_change_wait_for_the_design_and_no_planner_starts(signing):
    f = signing
    sign(f, screens_change=True)
    until(lambda: status(f) == "design", "signed")
    f.c.portal.call(f.service.go_on_rounds)
    assert f.planner == []


def test_a_stopped_planner_is_not_started_again_by_itself_but_a_person_can(signing):
    f = signing
    with f.service.conn() as c:  # no other work, so that the card is about the round
        c.execute("UPDATE task SET status = 'done'")
        c.commit()
    planning(f)
    assert card_title(f) == f"The crew is preparing {f.mid}"
    refused(lambda: f.c.portal.call(f.service.retry_round, "demo"), "NO_ROUND")  # it still runs
    stop(f, "planner")
    f.c.portal.call(f.service.go_on_rounds)
    assert len(f.planner) == 1
    assert card_title(f) != f"The crew is preparing {f.mid}"
    f.c.portal.call(f.service.retry_round, "demo")
    until(lambda: len(f.planner) == 2, "planner again")
    plan_write(f, f.tools[-1], milestone(f.mid, name="Export"))
    assert status(f) == "closed"


@pytest.mark.parametrize("role", ["analyst", "architect"])
def test_a_person_starts_a_stopped_writer_again(signing, role):
    f = signing
    f.c.portal.call(f.service.start_milestone, "demo", f.mid)
    started(f)
    if role == "architect":
        write(f, "analyst", delivers="CSV.", sections={}, screens_change=False, data_access=False)
        started(f, "architect")
    before = len(f.crew.told[role])
    stop(f, role)
    f.c.portal.call(f.service.retry_round, "demo")
    until(lambda: len(f.crew.told[role]) == before + 1, "again")
    stop(f, role)


def test_a_dropped_round_leaves_the_milestone_kept(signing):
    f = signing
    f.c.portal.call(f.service.start_milestone, "demo", f.mid)
    started(f)
    f.c.portal.call(f.service.drop_round, "demo")
    assert status(f) == "dropped"
    f.ok(f.c.put(f"{f.p}/roadmap/future/{f.mid}", json={"name": "Export", "goal": "Another goal."}))


@pytest.mark.parametrize("at", ["sign", "plan"])
def test_a_round_is_not_dropped_at_or_after_the_signature(signing, at):
    f = signing
    if at == "sign":
        card(f)
    else:
        planning(f)
    with pytest.raises(GateError) as e:
        f.c.portal.call(f.service.drop_round, "demo")
    assert e.value.code == "NO_ROUND" and status(f) == at


def test_a_restart_applies_a_signature_that_was_not_applied_and_starts_the_planner(signing):
    f = signing
    a = card(f)
    with f.service.conn() as c:  # approved, and the server stopped before anything followed
        c.execute("UPDATE approval SET status = 'approved' WHERE id = ?", (a["id"],))
        c.commit()
    f.c.portal.call(f.service.go_on_rounds)
    until(lambda: f.planner, "planner told")
    assert status(f) == "plan"


def test_a_restart_sends_back_a_rejection_that_was_not_sent(signing):
    f = signing
    a = card(f)
    with f.service.conn() as c:
        c.execute("UPDATE approval SET status = 'rejected', decision_note = 'Too wide.' WHERE id = ?", (a["id"],))
        c.commit()
    f.c.portal.call(f.service.go_on_rounds)
    until(lambda: any("Too wide." in t for t in f.crew.told["analyst"]), "analyst told")
    assert status(f) == "questions"


def test_a_restart_drops_a_round_whose_withdrawal_was_cut_off(signing):
    f = signing
    a = card(f)
    with f.service.conn() as c:  # withdrawn, and the server stopped before the round followed
        c.execute("UPDATE approval SET status = 'withdrawn' WHERE id = ?", (a["id"],))
        c.commit()
    f.c.portal.call(f.service.go_on_rounds)
    assert status(f) == "dropped" and why_ended(f, "dropped milestone round") == ["the signature was withdrawn"]


def test_a_restart_frees_a_planner_start_that_was_cut_off(signing):
    f = signing
    planning(f)
    stop(f, "planner")
    with f.service.conn() as c:
        c.execute("UPDATE milestone_round SET planner_run = ''")
        c.commit()
    f.c.portal.call(f.service.start_queue_at_boot)
    until(lambda: len(f.planner) == 2, "planner again")
    assert rounds(f)[0]["planner_run"]


def signed_in_again(f):
    f.service.get_mgr().auth_check = False


def retry(f):
    return f.c.portal.call(f.service.retry_round, "demo")


def test_a_planner_that_cannot_sign_in_is_not_started_again_by_itself_but_a_person_can(signing, monkeypatch):
    f = signing
    a = card(f)
    login_expires(f, monkeypatch)  # the run is written as failed, nothing is raised
    f.ok(f.decide(a["id"]))
    until(lambda: status(f) == "plan" and rounds(f)[0]["planner_run"], "the start failed")
    failed = rounds(f)[0]["planner_run"]
    f.c.portal.call(f.service.go_on_rounds)
    assert rounds(f)[0]["planner_run"] == failed and f.planner == []
    refused(lambda: retry(f), "START_FAILED")
    assert rounds(f)[0]["planner_run"] == failed
    signed_in_again(f)
    retry(f)
    until(lambda: f.planner, "planner told")
    plan_write(f, f.tools[-1], milestone(f.mid, name="Export"))
    assert status(f) == "closed"


def test_a_writer_that_cannot_sign_in_again_leaves_the_round_as_it_was(signing, monkeypatch):
    f = signing
    to_architect(f)
    old = rounds(f)[0]["architect_run"]
    ended(f, old)
    login_expires(f, monkeypatch)
    assert "could not start" in write(f, "analyst", **{**CHANGE, "delivers": "A PDF instead."})
    before = rounds(f)[0]
    refused(lambda: retry(f), "START_FAILED")
    now = rounds(f)[0]
    assert (now["architect_run"], now["architect_seen"]) == (old, before["architect_seen"])
    signed_in_again(f)
    told = len(f.crew.told["architect"])
    retry(f)
    until(lambda: len(f.crew.told["architect"]) > told, "architect again")
    assert "A PDF instead." in f.crew.told["architect"][-1]
    write(f, "architect", **ARCH_CHANGE)  # it was shown the proposal: its change is taken at once
    assert status(f) == "sign"


def test_an_analyst_that_cannot_sign_in_again_leaves_its_run_noted(signing, monkeypatch):
    f = signing
    f.c.portal.call(f.service.start_milestone, "demo", f.mid)
    started(f)
    old = rounds(f)[0]["analyst_run"]
    ended(f, old)
    login_expires(f, monkeypatch)
    refused(lambda: retry(f), "START_FAILED")
    assert (status(f), rounds(f)[0]["analyst_run"]) == ("questions", old)


def handed_off(f, role):
    """The run of `role` handed its work to a fresh run; the run id of that one."""
    mgr = f.service.get_mgr()
    old = rounds(f)[0][f"{role}_run"]

    async def agent(client, text, tools):
        f.crew.told[role].append(text)
        f.crew.tools[role] = tools
        if tools.lv.run_id == old:
            await tools.handoff("goal: x. done: nothing. next: write the change.")

    f.script.on[role] = agent
    f.c.portal.call(mgr.request_handoff, "demo", old)
    until(lambda: f.crew.tools[role].lv.run_id != old, "handed off")
    return f.crew.tools[role].lv.run_id


def test_a_run_that_took_over_is_not_started_again_and_ends_with_a_dropped_round(signing):
    f = signing
    f.c.portal.call(f.service.start_milestone, "demo", f.mid)
    started(f)
    successor = handed_off(f, "analyst")
    refused(lambda: retry(f), "NO_ROUND")
    f.c.portal.call(f.service.drop_round, "demo")
    assert status(f) == "dropped"
    until(lambda: ("demo", successor) not in f.service.get_mgr().live, "the successor stopped")


def test_the_card_stays_while_a_run_that_took_over_works(signing):
    f = signing
    with f.service.conn() as c:  # no other work, so that the card is about the round
        c.execute("UPDATE task SET status = 'done'")
        c.commit()
    f.c.portal.call(f.service.start_milestone, "demo", f.mid)
    started(f)
    handed_off(f, "analyst")
    assert card_title(f) == f"The crew is preparing {f.mid}"


def test_a_planner_start_waits_for_the_write_lock_before_it_looks_for_another(signing, monkeypatch):
    f = signing
    card(f)
    with f.service.conn() as c:  # signed, and no planner yet
        c.execute("UPDATE milestone_round SET status = 'plan'")
        c.commit()
    behind_a_writer(f, monkeypatch, "UPDATE milestone_round SET planner_run = 'somebody-else'",
                    lambda: f.service.plan_round("demo"))
    assert rounds(f)[0]["planner_run"] == "somebody-else" and f.planner == []


def test_a_retry_waits_for_the_write_lock_before_it_reads_the_round(signing, monkeypatch):
    f = signing
    f.c.portal.call(f.service.start_milestone, "demo", f.mid)
    started(f)
    ended(f, rounds(f)[0]["analyst_run"])
    refused(lambda: behind_a_writer(f, monkeypatch, "UPDATE milestone_round SET status = 'dropped'",
                                    lambda: f.service.retry_round("demo")), "NO_ROUND")
    assert len(f.crew.told["analyst"]) == 1


def test_a_drop_waits_for_the_write_lock_before_it_reads_the_round(signing, monkeypatch):
    f = signing
    f.c.portal.call(f.service.start_milestone, "demo", f.mid)
    started(f)
    refused(lambda: behind_a_writer(f, monkeypatch, "UPDATE milestone_round SET status = 'sign'",
                                    lambda: f.service.drop_round("demo")), "NO_ROUND")
    assert status(f) == "sign"


def test_the_planner_stays_with_its_milestone_after_the_round_is_closed(signing):
    f = signing
    tools = planning(f)
    plan_write(f, tools, milestone(f.mid, name="Export"))
    assert status(f) == "closed"
    refused(lambda: plan_write(f, tools, milestone(f.mid, name="Export"), milestone("M1", name="Core", item="R-6")),
            "OUT_OF_SCOPE")
    refused(lambda: plan_write(f, tools, milestone(f.mid, name="Export"),
                               {"id": "M9", "name": "Other", "items": [{"id": "R-8", "title": "x", "spec": "1. x",
                                                                        "tasks": [{"title": "x", "owns": ["x.py"]}]}]}),
            "OUT_OF_SCOPE")
    changed = milestone(f.mid, name="Export")  # its own item it may still change
    changed["items"][0]["title"] = "By name"
    plan_write(f, tools, changed)
    assert [r["title"] for r in f.sql("SELECT title FROM roadmap_item WHERE milestone_id = ?", f.mid)] == ["By name"]


def test_an_analyst_started_again_after_a_rejection_gets_the_reason_and_its_proposal(signing):
    f = signing
    a = card(f)
    f.ok(f.decide(a["id"], "reject", note="Only the names."))
    until(lambda: told(f, "Only the names.") and not kept_notes(f), "the first analyst told")
    ended(f, rounds(f)[0]["analyst_run"])
    before = len(f.crew.told["analyst"])
    retry(f)
    until(lambda: len(f.crew.told["analyst"]) > before, "analyst again")
    again = f.crew.told["analyst"][-1]
    assert "Only the names." in again and "A CSV download." in again and "Phase 2: CSV export." in again


def test_a_round_that_cannot_go_on_does_not_stop_the_round_of_another_project(signing):
    f = signing
    a = card(f)
    with f.service.conn() as c:
        cols = [r["name"] for r in c.execute("PRAGMA table_info(project)")]
        c.execute(f"INSERT INTO project ({', '.join(cols)}) SELECT {', '.join('?' if k in ('id', 'uid') else k for k in cols)}"
                  " FROM project WHERE id = 'demo'", ("another", "another"))
        # a round whose milestone is gone: its planner cannot even be told what to plan
        c.execute("INSERT INTO milestone_round (project_id, milestone_id, number, status, seen, created_at, updated_at)"
                  " VALUES ('another', 'M404', 1, 'plan', '{}', '', '')")
        c.execute("UPDATE approval SET status = 'approved' WHERE id = ?", (a["id"],))
        c.commit()
    f.c.portal.call(f.service.go_on_rounds)
    until(lambda: f.planner, "the planner of the other project told")
    assert f.sql("SELECT status FROM milestone_round WHERE project_id = 'demo'")[0]["status"] == "plan"


def test_the_answer_to_a_planner_that_is_gone_starts_the_planner_of_the_round(signing):
    f = signing
    tools = planning(f)
    f.c.portal.call(tools.ask_batch, [QUESTION])
    stop(f, "planner")
    go, first = threading.Event(), f.script.on["planner"]

    async def planner(client, text, tools):  # its turn stays open: what else it is to get stays kept
        await first(client, text, tools)
        await hold_open(go, WAIT_S)

    f.script.on["planner"] = planner
    [q] = f.approvals("stuck")
    f.ok(f.decide(q["id"], "answer", answer="Only the names."))
    until(lambda: len(f.planner) == 2, "planner again")
    assert "Only the names." in f.planner[-1] and "one milestone" in f.planner[-1] and status(f) == "plan"
    until(lambda: not f.service.background, "the answer is dealt with")
    assert not kept_answers(f)  # it is with this planner: it is not kept as a note to be told once more
    go.set()
    plan_write(f, f.tools[-1], milestone(f.mid, name="Export"))
    assert status(f) == "closed"


def test_a_plan_written_before_the_server_stopped_closes_the_round_at_restart(signing):
    f = signing
    tools = planning(f)
    plan_write(f, tools, milestone(f.mid, name="Export"))
    with f.service.conn() as c:  # the plan is there, the round did not follow
        c.execute("UPDATE milestone_round SET status = 'plan'")
        c.commit()
    f.c.portal.call(f.service.go_on_rounds)
    assert status(f) == "closed" and len(f.planner) == 1


def test_a_round_signed_while_dispatch_is_paused_is_planned_after_it(signing):
    f = signing
    a = card(f)
    f.ok(f.post("/build/dispatcher/pause", {"reason": "wait"}))
    f.ok(f.decide(a["id"]))
    until(lambda: status(f) == "plan" and f.sql("SELECT 1 FROM held_step WHERE step = 'plan_round'"), "the start is kept")
    assert f.planner == [] and rounds(f)[0]["planner_run"] is None
    f.ok(f.post("/build/dispatcher/resume", {"reason": "go on"}))
    until(lambda: f.planner, "planner told")
    assert rounds(f)[0]["planner_run"]


def test_a_run_end_while_dispatch_is_paused_keeps_the_start_of_the_planner(signing):
    f = signing
    a = card(f)
    f.ok(f.post("/build/dispatcher/pause", {"reason": "wait"}))
    f.ok(f.decide(a["id"]))
    until(lambda: status(f) == "plan" and f.sql("SELECT 1 FROM held_step WHERE step = 'plan_round'"), "the start is kept")
    with f.service.conn() as c:  # as after a signature given while another planner wrote: no start was tried or kept
        c.execute("DELETE FROM held_step WHERE step = 'plan_round'")
        c.commit()
    f.c.portal.call(f.service.go_on_rounds)  # what a run end does
    assert f.planner == [] and f.sql("SELECT 1 FROM held_step WHERE step = 'plan_round'")
    f.ok(f.post("/build/dispatcher/resume", {"reason": "go on"}))
    until(lambda: f.planner, "planner told")
    assert len(f.planner) == 1 and rounds(f)[0]["planner_run"]


def rejected_while_the_next_analyst_is_queued(f):
    """The analyst handed over, the run that takes over waits for a free place, and the round is sent back."""
    a = card(f)
    set_slots(f, 0)  # every start is queued: the run that takes over waits
    successor_of = rounds(f)[0]["analyst_run"]
    mgr = f.service.get_mgr()

    async def analyst(client, text, tools):
        f.crew.told["analyst"].append(text)
        f.crew.tools["analyst"] = tools
        if tools.lv.run_id == successor_of:
            await tools.handoff("goal: x. done: the proposal. next: wait for the signature.")

    f.script.on["analyst"] = analyst
    f.c.portal.call(mgr.request_handoff, "demo", successor_of)
    until(lambda: ("demo", successor_of) not in mgr.live, "the old run is gone")
    f.ok(f.decide(a["id"], "reject", note="Only the names."))
    until(lambda: status(f) == "questions" and kept_notes(f), "the note is kept")
    assert not told(f, "Only the names.")


def test_a_rejected_round_reaches_an_analyst_that_waits_for_a_free_place(signing):
    f = signing
    rejected_while_the_next_analyst_is_queued(f)
    # no wait for the queued run under the lock that the notes of all projects share: the hold is raised at once
    until(lambda: not f.service._round_note_lock.locked(), "the lock is free while the run is queued")
    refused(lambda: f.c.portal.call(f.service.round_note, *json.loads(kept_notes(f)[0]["args"])), "START_HELD")
    assert kept_notes(f) and not told(f, "Only the names.")
    set_slots(f, 5)
    until(lambda: told(f, "Only the names."), "the run that took over told")
    until(lambda: not kept_notes(f), "the note is with the analyst")


def test_a_rejected_round_reaches_an_analyst_whose_session_is_not_open_yet(signing, monkeypatch):
    f = signing
    rejected_while_the_next_analyst_is_queued(f)
    mgr = f.service.get_mgr()
    [queued] = mgr.coming("demo")
    opens, sent = {"go": False}, []
    for name in ("start", "resume"):
        real = getattr(mgr.adapter, name)

        async def slow(*a, real=real, **kw):
            while not opens["go"]:
                await asyncio.sleep(0.01)
            return await real(*a, **kw)

        monkeypatch.setattr(mgr.adapter, name, slow)
    send = mgr.send_message

    async def send_message(pid, run_id, text, *a, **kw):
        sent.append(run_id)
        return await send(pid, run_id, text, *a, **kw)

    monkeypatch.setattr(mgr, "send_message", send_message)
    waiter, new_waiters = f.service._round_note_when_up, []

    async def round_note_when_up(pid, run_id):
        new_waiters.append(run_id)
        await waiter(pid, run_id)

    monkeypatch.setattr(f.service, "_round_note_when_up", round_note_when_up)
    with f.service.conn() as c:
        c.execute("UPDATE project SET max_parallel_agents = 5 WHERE id = 'demo'")
        c.commit()
    # not set_slots: the wake returns only when the session is open
    woken = f.c.portal.start_task_soon(mgr.wake_queue)
    try:  # the session opens also when a check fails: the server cannot shut down while the start waits
        until(lambda: ("demo", queued) in mgr.live, "the run is started, its session is not open")
        # a run without a session cannot be told: no try that fails and is not made again, the note waits for the session
        refused(lambda: f.c.portal.call(f.service.round_note, *json.loads(kept_notes(f)[0]["args"])), "START_HELD")
        assert sent == [] and kept_notes(f)
        f.c.portal.call(asyncio.sleep, 0.2)
        assert new_waiters == []  # the one waiter from the queue goes on: it is not made again and again
    finally:
        opens["go"] = True
    woken.result(timeout=30)
    until(lambda: told(f, "Only the names."), "the run that took over told")
    until(lambda: not kept_notes(f), "the note is with the analyst")


def kept_answers(f):
    return f.sql("SELECT step, args FROM held_step WHERE step IN ('_tell_asker', 'planner_note')")


def test_an_answer_the_planner_of_the_round_cannot_be_told_is_kept(signing, monkeypatch):
    f = signing
    tools = planning(f)
    f.c.portal.call(tools.ask_batch, [QUESTION])
    mgr = f.service.get_mgr()
    send, refused_once = mgr.send_message, []

    async def send_message(pid, run_id, text, *args, **kw):
        if text.startswith("Answer to Q-") and not refused_once:  # the answer itself, sent to the asker
            refused_once.append(run_id)
            raise RunError(409, "RUN_NOT_ACTIVE", "the run is ending")
        return await send(pid, run_id, text, *args, **kw)

    monkeypatch.setattr(mgr, "send_message", send_message)
    [q] = f.approvals("stuck")
    f.ok(f.decide(q["id"], "answer", answer="Only the names."))
    until(lambda: refused_once, "the planner could not be told")
    until(lambda: not f.service.background, "the answer is dealt with")
    assert kept_answers(f) and not any("Only the names." in t for t in f.planner)
    f.c.portal.call(f.service.replay_held)
    until(lambda: any("Only the names." in t for t in f.planner), "planner told")
    until(lambda: not kept_answers(f), "the answer is with the planner")
