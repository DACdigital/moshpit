"""An idle lead is told again of what it has not decided, then the person decides; a restart tells it once."""

import asyncio

import pytest

from moshpit.flow import next_action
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
    set_rules(w.conn, "demo", ("spec", "lead", None, None), ("risky", "lead", None, None),
              ("stuck", "human", None, None), autonomy="autonomous")
    w.runs = Lead()
    w.lead = LeadAgent(lambda: w.runs, w.db_path, w.bus, clock=w.clock)
    yield w
    w.close()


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


def test_a_restart_does_not_start_the_count_again_and_tells_once(world):
    aid = world.gate("spec")["id"]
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

    async def lead(client, text, tools):
        got.append(text)

    f.script.on["lead"] = lead
    mgr = f.c.app.state.runs
    run = f.ok(f.post("/lead"), 201)["run_id"]
    f.until(lambda: got and mgr.lead_idle("demo", run), "idle after its turn")

    assert not mgr.lead_idle("demo", "A-01.99")
