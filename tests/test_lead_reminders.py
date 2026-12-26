"""An idle lead is told again of what it has not decided, then the person decides; a restart tells it once."""

import asyncio
from datetime import datetime

import pytest

from moshpit.flow import next_action
from moshpit.gates import approvals
from moshpit.lead import LeadAgent
from tests.test_approvals import set_rules
from tests.test_flow import build_flow  # noqa: F401  (a fixture)
from tests.test_lead_escalation import Runs, World

LEAD = ("demo", "A-01.1")


class Lead(Runs):
    def __init__(self):
        super().__init__([LEAD])
        self.idle, self.sent = True, []

    def lead_idle(self, pid, run_id):
        return self.idle

    async def send_message(self, pid, run_id, text, **_):
        self.sent.append(text)


@pytest.fixture
def world(tmp_path, repo):
    w = World(tmp_path, repo)
    set_rules(w.conn, "demo", ("spec", "lead", None, None), ("phase", "lead", None, None), ("risky", "lead", None, None),
              ("stuck", "human", None, None), autonomy="autonomous")
    w.runs = Lead()
    w.lead = LeadAgent(lambda: w.runs, w.db_path, w.bus, clock=w.clock)
    yield w
    w.close()


@pytest.fixture(params=["spec", "phase"])
def gate(request, monkeypatch):
    """A gate the lead waits for at a restart. A phase gate is the lead's only with the autonomous flow on."""
    if request.param == "phase":
        monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", True)
    return request.param


def step(world, minutes):
    """What the ticker does at that minute. Returns (reminded of, given to the person)."""
    async def go():
        world.minutes_after(minutes)
        reminded = await world.lead.remind()
        given = world.lead.escalate_unanswered()
        await asyncio.gather(*world.lead._senders.values())
        return reminded, given

    return asyncio.run(go())


def test_an_idle_lead_gets_two_reminders_in_one_message_each_and_then_the_person_decides(world):
    ids = [world.gate("spec")["id"], world.gate("risky")["id"]]

    assert step(world, 4) == ([], [])
    assert step(world, 5) == (ids, [])
    assert step(world, 9) == ([], [])
    assert step(world, 10) == (ids, [])
    assert step(world, 29) == ([], [])
    assert step(world, 30) == ([], ids)

    assert len(world.runs.sent) == 3  # two reminders, then one word that the person has them
    assert all(world.runs.sent[0].count(f"moshpit_decide({i}") == 1 for i in ids)
    assert world.runs.sent[0].startswith("Still open") and "waits for the person" in world.runs.sent[2]
    assert [world.row(i)["mode"] for i in ids] == ["human", "human"]
    assert [world.row(i)["status"] for i in ids] == ["open", "open"]  # nothing is decided by moshpit


def test_a_lead_that_worked_past_the_deadline_is_reminded_first(world):
    aid = world.gate("spec")["id"]
    world.runs.idle = False
    assert step(world, 45) == ([], [])

    world.runs.idle = True
    assert step(world, 46) == ([], [])  # its turn has only just ended
    assert step(world, 50) == ([aid], [])
    assert step(world, 55) == ([aid], [])
    assert step(world, 60) == ([], [aid])


def test_a_restart_does_not_start_the_count_again_and_tells_once(world, gate):
    aid = world.gate(gate)["id"]
    step(world, 5)
    step(world, 10)
    world.lead = LeadAgent(lambda: world.runs, world.db_path, world.bus, clock=world.clock)
    world.runs.sent.clear()

    async def go():
        await world.lead.wake()
        await asyncio.gather(*world.lead._senders.values())

    asyncio.run(go())
    assert len(world.runs.sent) == 1 and not world.runs.sent[0].startswith("Still open")

    assert step(world, 40) == ([], [aid])


def test_nothing_while_a_stop_or_pause_holds_and_all_at_once_when_it_ends(world):
    aid = world.gate("spec")["id"]
    world.conn.execute("INSERT INTO dispatch_state (project_id, paused_at) VALUES ('demo', 'now')")
    world.conn.commit()

    assert step(world, 40) == ([], [])
    assert world.runs.sent == []

    world.conn.execute("UPDATE dispatch_state SET paused_at = NULL")
    world.conn.commit()
    assert step(world, 41) == ([], [])
    assert len(world.runs.sent) == 1 and aid in world.runs.sent[0]


def test_a_supervised_project_has_no_reminder_and_keeps_its_gate(world):
    aid = world.gate("spec")["id"]
    world.conn.execute("UPDATE project SET autonomy = 'supervised'")
    world.conn.commit()

    assert step(world, 5) == ([], [])
    assert step(world, 24 * 60) == ([], [])

    async def go():
        await world.lead.wake()

    asyncio.run(go())
    assert world.runs.sent == [] and world.row(aid)["mode"] == "lead"


def wake(world):
    async def go():
        await world.lead.wake()
        await asyncio.gather(*world.lead._senders.values())

    asyncio.run(go())


def test_a_tool_approval_of_an_agent_that_has_ended_is_not_handed_on(world):
    aid = world.gate("risky")["id"]
    world.conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, started_at, ended_at, created_at)"
                       " VALUES ('demo', 'A-02.1', 'r1', 'A-02', 'build', 'interrupted', 'now', 'now', 'now')")
    world.conn.execute("UPDATE approval SET run_id = 'A-02.1'")
    world.conn.commit()

    assert step(world, 5) == ([], [])
    assert step(world, 24 * 60) == ([], [])
    assert world.row(aid)["mode"] == "lead" and world.runs.sent == []


@pytest.mark.parametrize("hold", [
    "INSERT INTO dispatch_state (project_id, paused_at) VALUES ('demo', 'now')",
    "INSERT INTO start_stop (project_id, scope, stopped_at) VALUES ('demo', 'project', 'now')"])
def test_a_stop_or_pause_with_no_live_lead_hands_nothing_to_the_person(world, hold):
    aid = world.gate("spec")["id"]
    world.runs.live.clear()
    world.conn.execute(hold)
    world.conn.commit()

    assert step(world, 24 * 60) == ([], [])
    wake(world)  # a server start during the stop tells nobody either
    world.runs.live.append(LEAD)
    wake(world)

    assert world.runs.sent == [] and world.row(aid)["mode"] == "lead"


def test_with_no_live_lead_one_start_covers_every_waiting_approval(world, monkeypatch):
    ids = [world.gate("spec")["id"] for _ in range(3)]
    world.runs.live.clear()
    told = []

    async def on_lead_approval(pid, approval_id, **_):
        told.append(approval_id)

    monkeypatch.setattr(world.lead, "on_lead_approval", on_lead_approval)
    wake(world)

    assert told == ids[:1]


def test_an_overdue_approval_at_a_restart_goes_to_the_new_lead_first(world, gate, monkeypatch):
    aid = world.gate(gate)["id"]
    world.runs.live.clear()
    world.runs.idle = False

    async def on_lead_approval(pid, approval_id, **_):
        world.runs.live.append(LEAD)

    monkeypatch.setattr(world.lead, "on_lead_approval", on_lead_approval)
    world.minutes_after(24 * 60)
    world.lead = LeadAgent(lambda: world.runs, world.db_path, world.bus, clock=world.clock, auto_start=True,
                           tick_s=3600)  # start() itself: the hand-over at start-up is part of it
    monkeypatch.setattr(world.lead, "on_lead_approval", on_lead_approval)

    async def go():
        await world.lead.start()
        for _ in range(500):
            if world.runs.live:
                break
            await asyncio.sleep(0.01)
        await world.lead.stop()

    asyncio.run(go())
    assert world.row(aid)["mode"] == "lead"

    assert step(world, 24 * 60 + 1) == ([], [])
    assert step(world, 24 * 60 + 90) == ([], [aid])


def test_a_lead_told_again_at_a_restart_has_five_minutes_before_the_next_word(world, gate):
    aid = world.gate(gate)["id"]
    step(world, 5)
    step(world, 10)
    world.lead = LeadAgent(lambda: world.runs, world.db_path, world.bus, clock=world.clock)
    world.minutes_after(40)
    wake(world)

    assert step(world, 41) == ([], [])
    assert step(world, 45) == ([], [aid])


@pytest.mark.parametrize("gate", ["spec", "stuck"])
def test_a_lead_that_is_never_idle_keeps_it_at_most_three_timeouts(world, gate):
    aid = world.gate(gate)["id"]
    world.runs.idle = False

    assert step(world, 89) == ([], [])
    assert step(world, 90) == ([], [aid])
    assert world.row(aid)["status"] == "open"


def test_a_supervised_question_gets_no_reminder_and_goes_to_the_person_on_time(world):
    aid = world.gate("stuck")["id"]
    world.conn.execute("UPDATE project SET autonomy = 'supervised'")
    world.conn.commit()

    assert step(world, 5) == ([], [])
    assert step(world, 10) == ([], [])
    wake(world)
    assert world.runs.sent == []
    assert step(world, 30) == ([], [aid])


def test_the_hand_over_itself_asks_for_both_reminders_and_an_idle_lead(world):
    aid = world.gate("spec")["id"]
    world.minutes_after(30)
    assert world.lead.escalate_unanswered() == []  # nothing was said to the lead yet

    step(world, 31)
    step(world, 36)
    world.runs.idle = False
    world.minutes_after(42)
    assert world.lead.escalate_unanswered() == []  # it started a turn since the last look

    world.runs.idle = True
    assert world.lead.escalate_unanswered() == [aid]


def test_one_reminder_that_cannot_be_made_does_not_cost_the_others_theirs(world, monkeypatch):
    ids = [world.gate("spec")["id"], world.gate("spec")["id"]]
    told = []

    async def on_lead_approval(pid, approval_id, **_):
        if approval_id == ids[0]:
            raise RuntimeError("no text")
        told.append(approval_id)

    monkeypatch.setattr(world.lead, "on_lead_approval", on_lead_approval)

    assert step(world, 5) == (ids, [])
    assert told == ids[1:]


def test_the_card_says_the_lead_is_deciding_the_specs(world, monkeypatch):
    monkeypatch.setattr(next_action.buildstart, "setup_text", lambda *a: None)  # the project has no test command
    world.conn.execute("UPDATE project SET current_phase = 'build'")
    world.conn.execute("INSERT INTO task (project_id, uid, id, phase_id, title, status, branch, created_by, created_at)"
                       " VALUES ('demo', 'u1', 'T-1', 'build', 'Planned', 'spec', 'task/t-1', 'A-01', 'now')")
    world.gate("spec")
    world.gate("spec")

    action = next_action.compute(world.conn, "demo")["action"]

    assert action["title"] == "The lead is deciding 2 specs"


def test_the_server_tells_the_lead_at_start_and_its_ticker_reminds(world):
    aid = world.gate("spec")["id"]
    world.lead = LeadAgent(lambda: world.runs, world.db_path, world.bus, clock=world.clock, auto_start=True,
                           tick_s=0.01)

    async def go():
        world.minutes_after(5)
        await world.lead.start()
        for _ in range(500):
            if world.runs.sent:
                break
            await asyncio.sleep(0.01)
        world.minutes_after(10)
        for _ in range(500):
            if len(world.runs.sent) >= 2:
                break
            await asyncio.sleep(0.01)
        await world.lead.stop()

    asyncio.run(go())

    assert aid in world.runs.sent[0] and not world.runs.sent[0].startswith("Still open")
    assert world.runs.sent[1].startswith("Still open")


def test_the_run_manager_says_when_the_lead_has_nothing_to_do(build_flow):  # noqa: F811
    f = build_flow
    got = []

    busy = []

    async def lead(client, text, tools):
        busy.append(mgr.lead_idle(*mgr.lead_runs("demo")[0]))
        got.append(text)

    f.script.on["lead"] = lead
    mgr = f.c.app.state.runs
    run = f.ok(f.post("/lead"), 201)["run_id"]
    f.until(lambda: got and mgr.lead_idle("demo", run), "idle after its turn")

    assert busy == [False]  # in its turn it has something to do
    assert not mgr.lead_idle("demo", "A-01.99")


def test_a_long_pause_ends_with_no_free_place_and_the_queued_lead_keeps_its_specs(build_flow):  # noqa: F811
    f = build_flow
    app = f.c.app
    lead, mgr = app.state.lead, app.state.runs
    now = [0.0]  # set from the specs' own stamp once they are raised
    lead.clock, lead.auto_start, mgr.global_cap = lambda: now[0], True, 0
    with app.state.flow.conn() as c:
        set_rules(c, "demo", ("spec", "lead", None, None), autonomy="autonomous")

    async def specs():
        with app.state.flow.conn() as c:
            raised = [approvals.raise_gate(c, app.state.bus, "demo", "spec", "Spec").approval for _ in range(2)]
        now[0] = datetime.fromisoformat(raised[-1]["created_at"]).timestamp()
        return [a["id"] for a in raised]

    async def tick():
        await lead.remind()
        return lead.escalate_unanswered()

    f.ok(f.post("/build/dispatcher/pause", {"reason": "night"}))
    ids = f.c.portal.call(specs)
    now[0] += 10 * 3600
    assert f.c.portal.call(tick) == []

    f.ok(f.post("/build/dispatcher/resume", {"reason": "morning"}))
    assert f.c.portal.call(tick) == []  # the same tick: the lead has been asked for and waits for a place
    assert not mgr.lead_runs("demo") and [q["project_id"] for q in mgr.queued("demo")] == ["demo"]

    now[0] += 31 * 60
    assert f.c.portal.call(tick) == ids
