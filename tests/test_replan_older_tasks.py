"""A replan that changes a spec and adds a task to the item: the tasks the item had already get the new text and a
card that releases them, so none of them is left in spec with nothing to move it."""

import copy

from moshpit.gates import approvals
from tests.flow_env import until

FIRST = {"title": "Add", "owns": ["add.py"], "description": "Keep USAGE unchanged.", "role": "backend-dev"}
V1 = {"milestones": [{"id": "M1", "name": "Core", "items": [
    {"id": "R-1", "title": "Add", "spec": "1. add works.", "tasks": [FIRST]}]}]}


def second_version():
    plan = copy.deepcopy(V1)
    item = plan["milestones"][0]["items"][0]
    item["spec"] = "1. add works.\n2. USAGE lists add."
    item["tasks"] = [{**FIRST, "description": "List add in USAGE.", "covers": "1"},
                     {"title": "Help", "owns": ["help.py"], "description": "Help.", "role": "backend-dev", "covers": "2"}]
    return plan


def open_specs(f):
    return {a["id"]: a for a in f.approvals("spec")}


def test_a_rejected_task_is_released_by_the_new_spec(build_api):
    client, f = build_api()
    plans = [V1, second_version()]

    async def planner(c, text, tools):
        await tools.plan_write(plans.pop(0))

    with client:
        f.script.on["planner"] = planner
        f.ok(f.post("/planning/start"), 201)
        first = until(lambda: list(open_specs(f)), "the first spec card", observe=f.why_no_plan)[0]
        f.ok(f.decide(first, "reject", note="List add in the help text too."))
        cards = until(lambda: len(open_specs(f)) == 2 and list(open_specs(f)), "a card for each task",
                      observe=f.why_no_plan)
        for card in cards:
            f.ok(f.decide(card))

        assert {t["id"]: t["status"] for t in f.get("/tasks").json()["items"]} == {"T-1": "ready", "T-2": "ready"}
        text = f.task("T-1")["description"]
        assert "List add in USAGE." in text and "unchanged" not in text and "Spec: .moshpit/specs/R-1.md" in text


def stuck_by_an_earlier_version(f):
    """The state the fault left: the card of T-1 was rejected, a later card approved the spec, T-1 got none."""
    with f.c.app.state.flow.conn() as c:
        approvals.raise_gate(c, f.c.app.state.bus, "demo", "spec", "Approve changed spec R-1", role="planner",
                             payload={"item_id": "R-1", "changed": True, "held_tasks": []})


def test_a_task_already_left_in_spec_gets_a_card_at_server_start(build_api):
    client, f = build_api()

    plans = [V1]

    async def planner(c, text, tools):
        if plans:  # the reject starts the planner again: this one writes nothing then
            await tools.plan_write(plans.pop(0))

    with client:
        f.script.on["planner"] = planner
        f.ok(f.post("/planning/start"), 201)
        first = until(lambda: list(open_specs(f)), "the spec card", observe=f.why_no_plan)[0]
        f.ok(f.decide(first, "reject", note="No."))
        stuck_by_an_earlier_version(f)
        later = next(iter(open_specs(f)))
        f.ok(f.decide(later))
        assert f.task("T-1")["status"] == "spec" and not open_specs(f)

        f.c.portal.call(f.c.app.state.flow.start_queue_at_boot)
        cards = until(lambda: list(open_specs(f).values()), "a card for T-1")
        assert cards[0]["task_id"] == "T-1"
        assert "The spec of R-1 was rewritten" in f.task("T-1")["description"]
        f.c.portal.call(f.c.app.state.flow.start_queue_at_boot)  # the next start adds nothing
        f.ok(f.decide(cards[0]["id"]))
        assert f.task("T-1")["status"] == "ready" and not open_specs(f)


def test_a_ready_task_waits_for_the_card_of_the_new_spec(build_api):
    client, f = build_api()
    with client:
        f.plan_and_approve_specs(V1)
        plans = [second_version()]

        async def planner(c, text, tools):
            await tools.plan_write(plans.pop(0))

        f.script.on["planner"] = planner
        f.ok(f.post("/planning/start"), 201)
        cards = until(lambda: len(open_specs(f)) == 2 and open_specs(f), "a card for each task", observe=f.why_no_plan)
        assert {a["task_id"] for a in cards.values()} == {"T-1", "T-2"} and f.task("T-1")["status"] == "spec"
        for card in cards:
            f.ok(f.decide(card))
        assert f.task("T-1")["status"] == "ready"


def test_cards_of_one_writing_decided_differently_get_no_new_card(build_api):
    """A person rejects the card of one task and approves the card of the other: nothing was rewritten since."""
    client, f = build_api()
    plan = second_version()
    with client:
        async def planner(c, text, tools):
            if plan:
                await tools.plan_write(copy.deepcopy(plan))
                plan.clear()

        f.script.on["planner"] = planner
        f.ok(f.post("/planning/start"), 201)
        cards = until(lambda: len(open_specs(f)) == 2 and list(open_specs(f).values()), "two cards",
                      observe=f.why_no_plan)
        one, other = sorted(cards, key=lambda a: a["task_id"])
        f.ok(f.decide(one["id"], "reject", note="Not this one."))
        f.ok(f.decide(other["id"]))
        f.c.portal.call(f.c.app.state.flow.start_queue_at_boot)
        f.ok(f.post("/planning/start"), 201)  # a round trip through the server's loop: the start's steps ran
        assert not open_specs(f)
