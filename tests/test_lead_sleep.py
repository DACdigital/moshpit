"""Time in which the server did not run does not count against the lead: after a night with a closed lid an open
question is still the lead's."""

import asyncio

from moshpit.gates import approvals
from moshpit.lead import LeadAgent
from moshpit.loader import DEFAULT_ANSWER_TIMEOUT_MIN
from tests.test_approvals import LEAD
from tests.test_lead_escalation import Runs, world  # noqa: F401  (a fixture)
from tests.waiting import until_async

NIGHT_MIN = 8 * 60


def test_a_night_asleep_does_not_hand_the_leads_question_to_the_person(world):  # noqa: F811
    runs = Runs()
    lead = LeadAgent(lambda: runs, world.db_path, world.bus, clock=world.clock, tick_s=0.01)
    a = world.ask()

    async def ticks(n: int) -> None:
        seen = runs.calls
        await until_async(lambda: runs.calls >= seen + n, "the ticker to go round")

    async def go():
        await lead.start()
        try:
            await ticks(2)
            world.advance(NIGHT_MIN)  # asleep: the wall clock moved, the server did not run
            await ticks(3)
            return world.row(a["id"])
        finally:
            await lead.stop()

    row = asyncio.run(go())
    assert DEFAULT_ANSWER_TIMEOUT_MIN < NIGHT_MIN
    assert row["mode"] == "lead" and not row["escalated"]


def slept(world) -> LeadAgent:  # noqa: F811
    """A lead agent that ticked every minute, then slept for a night."""
    lead = LeadAgent(lambda: None, world.db_path, world.bus, clock=world.clock, tick_s=60)
    lead.ticked()
    world.advance(NIGHT_MIN)
    lead.ticked()
    return lead


def test_after_the_night_the_leads_answer_still_counts(world):  # noqa: F811
    a = world.ask()
    lead = slept(world)
    assert lead.escalate_unanswered() == []
    approvals.decide(world.conn, world.bus, "demo", a["id"], "answer", answer="btree", decider_kind="lead",
                     decider_id=LEAD)
    assert world.row(a["id"])["status"] == "answered"


def test_the_timeout_runs_again_from_the_wake(world):  # noqa: F811
    a = world.ask()
    lead = slept(world)
    for _ in range(DEFAULT_ANSWER_TIMEOUT_MIN - 1):
        world.advance(1)
        lead.ticked()
        assert lead.escalate_unanswered() == []
    world.advance(1)
    lead.ticked()
    assert lead.escalate_unanswered() == [a["id"]]


def test_a_server_start_is_not_a_gap(world):  # noqa: F811
    a = world.ask()
    world.advance(NIGHT_MIN)
    lead = LeadAgent(lambda: None, world.db_path, world.bus, clock=world.clock)
    lead.ticked()  # the first round after a start has nothing before it
    assert lead.escalate_unanswered() == [a["id"]]
