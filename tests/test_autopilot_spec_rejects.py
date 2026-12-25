"""The lead may reject specs three times since a person last decided one. Then moshpit starts no planner again for a
rejected spec, says why once and waits for a person."""

import asyncio
from functools import partial

import pytest

from moshpit.gates import approvals
from tests.test_autopilot_advance import advance, auto, flow, rows, told  # noqa: F401
from tests.test_autopilot_planning import build, card, over, planners  # noqa: F401
from tests.test_approvals import set_rules

FOUR = {"milestones": [{"id": "M1", "name": "Core", "items": [
    {"id": f"R-{n}", "title": f"Part {n}", "spec": f"Context: a toy.\n\n1. Part {n} works.",
     "tasks": [{"title": f"Build part {n}", "owns": [f"p{n}.py"], "description": "Write it.", "role": "backend-dev"}]}
    for n in range(1, 5)]}]}


def planned_project(f):
    """One planner wrote four specs; the planners after it answer in words only."""
    with f.c.app.state.flow.conn() as c:
        set_rules(c, "demo", ("spec", "lead", None, None), autonomy="autonomous")

    async def writes(client, text, tools):
        await tools.plan_write(FOUR)

    f.script.on["planner"] = writes
    advance(f)
    f.until(lambda: len(f.approvals("spec")) == 4, "spec gates")
    over(f)
    f.script.on.pop("planner")
    return [a["id"] for a in f.approvals("spec")]


def lead_rejects(f, aid):
    engine = f.c.app.state.runs.gate
    engine.flow = f.c.app.state.flow  # as the app wires it: a lead decision has the same effects as a person's
    lead = f.sql("SELECT id FROM agent WHERE role_id = 'lead'")[0]["id"]
    f.c.portal.call(partial(engine.decide, aid, "reject", "Too wide", lead, project_id="demo"))


def rejected(f, aid, by_lead=True, ends=True):
    """Reject, and wait for what follows: the planner of the note, if one starts. `ends`: moshpit stops its run."""
    if by_lead:
        lead_rejects(f, aid)
    else:
        f.ok(f.decide(aid, "reject", note="Too wide"))
    f.c.portal.call(asyncio.sleep, 0.3)
    if ends:
        over(f)
    else:
        f.until(lambda: not f.c.app.state.runs.role_busy("demo", "planner"), "turn over")


def count(f):
    with f.c.app.state.flow.conn() as c:
        return approvals.lead_rejects(c, "demo", "build")[0]


def gave_up(f):
    return [(s, d["reason"]) for s, d in rows(f, "autopilot gave up")]


def test_the_third_lead_reject_starts_no_planner_and_waits_for_a_person(build):
    f = build
    ids = planned_project(f)
    for n in (1, 2):
        rejected(f, ids[n - 1])
        assert planners(f) == 1 + n and gave_up(f) == []
    rejected(f, ids[2])
    f.until(lambda: gave_up(f), "gave up")
    rejected(f, ids[3])
    assert planners(f) == 3 and count(f) == 4
    assert len(gave_up(f)) == 1 and gave_up(f)[0][0] == "spec_review"
    assert "3 times" in gave_up(f)[0][1] and "Too wide" in gave_up(f)[0][1]
    f.until(lambda: told(f), "lead told")
    a = card(f)
    assert a["title"] == "moshpit stopped trying" and "3 times" in a["detail"] and a["item"] == "R-1"


@pytest.mark.parametrize("person", ["rejects", "starts planning"])
def test_what_a_person_decides_starts_the_count_anew(build, person):
    f = build
    ids = planned_project(f)
    rejected(f, ids[0])
    rejected(f, ids[1])
    if person == "rejects":
        rejected(f, ids[2], by_lead=False)
    else:
        f.ok(f.post("/planning/start"), 201)
        over(f)
    before = planners(f)
    rejected(f, ids[3])
    assert count(f) == 1 and planners(f) == before + 1 and gave_up(f) == []
    assert card(f)["title"] != "moshpit stopped trying"


@pytest.mark.parametrize("off", ["switch off", "supervised"])
def test_without_the_autonomous_flow_each_reject_reaches_a_planner(build, monkeypatch, off):
    f = build
    ids = planned_project(f)
    if off == "switch off":
        monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", False)
    else:
        f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "supervised"}))
    for aid in ids:
        rejected(f, aid, ends=False)
    assert sum("rejected the spec" in text for role, text in f.script.calls if role == "planner") == 4
    assert gave_up(f) == []
    assert card(f)["title"] != "moshpit stopped trying"


def test_a_note_that_still_waits_starts_no_planner_either(build):
    f = build
    ids = planned_project(f)
    for aid in ids[:3]:
        rejected(f, aid)
    with f.c.app.state.flow.conn() as c:
        c.execute("INSERT INTO held_step (project_id, step, args, held_at) VALUES ('demo', 'planner_note',"
                  " '[\"demo\", \"An older note\"]', '2026-01-01')")
        c.commit()
    f.c.portal.call(f.c.app.state.flow.deliver_planner_notes, "demo")
    assert planners(f) == 3


def test_a_rejected_scenario_set_is_not_a_rejected_spec(build):
    f = build
    with f.c.app.state.flow.conn() as c:
        set_rules(c, "demo", ("spec", "lead", None, None), autonomy="autonomous")
        a = approvals.raise_gate(c, f.c.app.state.flow.bus, "demo", "spec", "Scenarios",
                                 payload={"kind": "scenarios", "item_id": "R-1"}).approval
        approvals.decide(c, f.c.app.state.flow.bus, "demo", a["id"], "reject", decider_kind="lead", decider_id="A-01",
                         note="Thin")
    assert count(f) == 0
