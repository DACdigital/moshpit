"""One spec can have two approvals: one for each task of a first writing, or two for a spec written anew twice.
A spec that the lead sends back in a pass is not released by its other approval, in either order."""

import asyncio
import json
import threading
from functools import partial

import pytest

from moshpit.gates import approvals
from moshpit.workers.mcp import build_tools
from tests.test_autopilot_advance import advance, auto, flow  # noqa: F401
from tests.test_autopilot_planning import build, card, over  # noqa: F401
from tests.test_autopilot_spec_rejects import gave_up, rounds, spec_of
from tests.test_approvals import set_rules
from tests.waiting import hold_open

ORDERS = pytest.mark.parametrize("order", [("reject", "approve"), ("approve", "reject")], ids=" then ".join)


def planned(f, tasks, autonomy="autonomous"):
    """A planner that writes R-1 anew, twice in a run after the first. Returns the lead's decide tool."""
    writings, lead = [], []

    async def planner(client, text, tools):
        for _ in range(1 if not writings else 2):
            writings.append(text)
            await tools.plan_write({"milestones": [{"id": "M1", "name": "Core",
                                                    "items": [spec_of("R-1", tasks, len(writings))]}]})

    async def keep(client, text, tools):
        lead[:] = [next(t for t in build_tools(tools, True, "lead") if t.name == "moshpit_decide")]

    with f.c.app.state.flow.conn() as c:
        set_rules(c, "demo", ("spec", "lead" if autonomy == "autonomous" else "human", None, None), autonomy=autonomy)
    f.script.on.update({"planner": planner, "lead": keep})
    f.c.app.state.runs.gate.flow = f.c.app.state.flow  # as the app wires it
    if autonomy == "autonomous":
        advance(f)
    else:
        f.ok(f.post("/planning/start"), 201)
    f.until(lambda: len(open_gates(f)) == tasks, "spec gates")
    over(f)
    if autonomy == "autonomous":
        f.until(lambda: lead, "the lead's tools")
    return lead


def open_gates(f):
    return [r["id"] for r in f.sql("SELECT id FROM approval WHERE gate = 'spec' AND status = 'open' ORDER BY rowid")]


def decide(f, lead, aid, decision):
    out = f.c.portal.call(partial(lead[0].handler, {"approval_id": aid, "decision": decision, "reason": "Too wide"}))
    assert not out.get("is_error"), out


def settled(f):
    f.c.portal.call(asyncio.sleep, 0.5)
    over(f)


def lead_answers(f, lead, order):
    """One pass: the first of the open approvals gets order[0], the next order[1]."""
    f.until(lambda: len(open_gates(f)) >= 2, "two approvals of the spec")
    for n, aid in enumerate(open_gates(f)):
        decide(f, lead, aid, order[0] if n == 0 else order[1])
    settled(f)


def reject_all(f, lead):
    """Reject every open spec gate. A reject starts the rewrite at once, and a changed gate raised while another
    gate of the same spec is still open holds only the tasks without an open gate of their own. So the planner is
    held until every gate is rejected: then each changed gate of the rewrite holds both tasks, as the test means to
    check. The hold is the planner turn itself, so no writing lands between the two rejects."""
    f.until(lambda: open_gates(f), "a spec gate")
    gates = open_gates(f)
    release = threading.Event()
    write = f.script.on["planner"]

    async def held(client, text, tools):
        await hold_open(release)
        return await write(client, text, tools)

    f.script.on["planner"] = held
    try:
        for aid in gates:
            decide(f, lead, aid, "reject")
    finally:
        f.script.on["planner"] = write
        release.set()
    settled(f)


def state(f):
    """(statuses of the tasks, status of the spec, the specs that count as sent back)"""
    with f.c.app.state.flow.conn() as c:
        back = approvals.specs_sent_back(c, "demo")
    return (sorted({r["status"] for r in f.sql("SELECT status FROM task")}),
            f.sql("SELECT status FROM spec")[0]["status"], back)


@ORDERS
@pytest.mark.parametrize("number", [1, 2, 3], ids=["pass 1", "pass 2", "pass 3, the limit"])
def test_a_spec_sent_back_is_not_released_by_its_other_approval(build, order, number):
    f = build
    lead = planned(f, 2)  # after the first writing, two approvals of a changed spec that both hold both tasks
    for _ in range(number - 1):
        reject_all(f, lead)
    seen = []
    if number > 1:  # the next writing must be the one that is answered
        f.until(lambda: len(open_gates(f)) >= 2, "two changed gates")
        payloads = [json.loads(f.sql("SELECT payload FROM approval WHERE id = ?", a)[0]["payload"]) for a in open_gates(f)]
        assert {(p["changed"], len(p["held_tasks"])) for p in payloads} == {(True, 2)}
    assert rounds(f) == number - 1
    f.script.on["planner"] = partial(_no_writing, seen)  # no new writing while the lead answers

    lead_answers(f, lead, order)

    assert state(f) == (["spec"], "draft", ["R-1"])
    assert rounds(f) == number
    if number == 3:
        f.until(lambda: gave_up(f), "gave up")
        c = card(f)
        assert (c["title"], c["item"]) == ("moshpit stopped trying", "R-1")


async def _no_writing(seen, client, text, tools):
    seen.append(text)


def test_the_take_back_reaches_every_task_the_released_approval_held(build):
    """A spec written anew lists its held tasks in another order each time, so two approvals can name the same first."""
    f = build
    lead = planned(f, 2)
    reject_all(f, lead)
    f.until(lambda: len(open_gates(f)) == 4, "four changed gates")
    f.script.on["planner"] = partial(_no_writing, [])
    named = [f.sql("SELECT task_id FROM approval WHERE id = ?", a)[0]["task_id"] for a in open_gates(f)]
    first, second = [a for a, t in zip(open_gates(f), named, strict=True) if t == max(named, key=named.count)][:2]

    decide(f, lead, first, "approve")
    decide(f, lead, second, "reject")
    settled(f)

    assert state(f)[:2] == (["spec"], "draft")  # two gates of the newest writing are still open


@pytest.mark.parametrize("started", ["building", "review", "stuck"])
def test_a_task_whose_build_started_goes_on_and_the_record_says_so(build, started):
    f = build
    lead = planned(f, 2)
    f.script.on["planner"] = partial(_no_writing, [])
    first, second = open_gates(f)
    decide(f, lead, first, "approve")
    task = f.sql("SELECT task_id FROM approval WHERE id = ?", first)[0]["task_id"]
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET status = ? WHERE id = ?", (started, task))
        c.commit()

    decide(f, lead, second, "reject")

    assert f.sql("SELECT status FROM task WHERE id = ?", task)[0]["status"] == started
    said = f.sql("SELECT object_id, detail FROM audit_event WHERE action = 'spec sent back after its build started'")
    assert [r["object_id"] for r in said] == [task] and second in said[0]["detail"]


@ORDERS
def test_in_supervised_mode_each_answer_of_the_person_stands(build, order):
    f = build
    planned(f, 2, autonomy="supervised")
    # the reject starts a planner: a new writing would rightly hold the task that the approval released
    f.script.on["planner"] = partial(_no_writing, [])

    for aid, decision in zip(open_gates(f), order, strict=True):
        f.ok(f.decide(aid, decision, note="Too wide"))

    assert sorted(r["status"] for r in f.sql("SELECT status FROM task")) == ["ready", "spec"]
