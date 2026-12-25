"""A run without a task ends when its turn's work is over, no agent is started twice, and a po-agent that a person
stopped or that cannot start is not restarted on every dispatcher pass."""

import asyncio
import threading

from moshpit.runs.manager import RunError
from tests.test_acceptance import acc, po_run_ids, scenario_gates  # noqa: F401  (acc is a fixture)
from tests.test_advisor import PLAN2, build, plan, proposing  # noqa: F401  (build is a fixture)
from tests.waiting import hold_open

WAITS = "po-agent waits for a person"


def runs_of(f, role):
    return f.sql("SELECT r.id, r.agent_id, r.status FROM run r JOIN agent a ON a.project_id = r.project_id AND"
                 " a.id = r.agent_id WHERE a.role_id = ? ORDER BY r.rowid", role)


def actions(f, action):
    return f.sql("SELECT detail FROM audit_event WHERE action = ?", action)


def agents_of(f, role):
    return [r["id"] for r in f.sql("SELECT id FROM agent WHERE role_id = ? ORDER BY id", role)]


def ended(f, role, n):
    return lambda: len(r := runs_of(f, role)) == n and all(x["status"] != "running" for x in r) and r


def pass_over(f):
    f.c.portal.call(f.c.app.state.flow.acceptance_step, "demo")


# the end of a run ---------------------------------------------------------------------------------

def test_the_planner_run_ends_at_turn_end_after_it_wrote_the_plan(acc):
    f = acc
    f.plan_and_approve_specs()  # its planner writes the plan and says nothing else
    assert f.until(ended(f, "planner", 1), "planner run ended")[0]["status"] == "finished"


def test_a_replan_ends_when_its_planner_wrote_the_plan(build):
    f = build
    plan(f, PLAN2)
    f.script.on["advisor"] = proposing(1)
    f.ok(f.post("/advisor", {}), 201)
    aid = f.until(lambda: f.get("/inbox").json()["proposals"], "proposal")[0]["id"]

    async def lead(client, text, tools):
        if "The PO accepted advisor proposal" in text:
            await tools.replan(aid, "Remove R-2 and cancel its task.")

    async def planner(client, text, tools):
        if text.startswith("Replan for project"):
            await tools.plan_write(PLAN2)
    f.script.on.update({"lead": lead, "planner": planner})
    before = len(runs_of(f, "planner"))
    f.ok(f.decide(aid, note="agreed"))
    flow = f.c.app.state.flow

    def over():
        with flow.conn() as c:
            return len(runs_of(f, "planner")) > before and runs_of(f, "planner")[-1]["status"] == "finished" \
                and flow.replan_state(c, "demo") is None
    f.until(over, "the replan ended")


def test_a_po_agent_that_wrote_nothing_is_nudged_once_and_then_its_run_ends(acc):
    f, prompts = acc, []

    async def po(client, text, tools):
        prompts.append(text)
    f.script.on["po-agent"] = po
    f.plan_and_approve_specs()
    assert f.until(ended(f, "po-agent", 1), "po-agent run ended")[0]["status"] == "finished"
    assert len(prompts) == 2 and "moshpit_scenarios_write" in prompts[1]


def test_a_po_agent_that_writes_after_the_nudge_gets_its_gate(acc):
    f, prompts = acc, []

    async def po(client, text, tools):
        prompts.append(text)
        if len(prompts) == 2:
            await tools.scenarios_write("R-1", f.scenarios, None)
    f.script.on["po-agent"] = po
    f.plan_and_approve_specs()
    f.until(lambda: scenario_gates(f), "scenarios gate")
    f.until(ended(f, "po-agent", 1), "po-agent run ended")


def test_the_restart_limit_counts_po_agent_runs_that_ended_with_nothing_written(acc):
    f = acc

    async def po(client, text, tools):
        return None
    f.script.on["po-agent"] = po
    f.plan_and_approve_specs()
    for n in (1, 2, 3, 4):
        f.until(ended(f, "po-agent", n), f"po-agent run {n} ended")
        pass_over(f)
    pass_over(f)
    assert len(runs_of(f, "po-agent")) == 4 and len(actions(f, "restarted po-agent")) == 3


# a run that is still launching is busy --------------------------------------------------------------

def both(f, *calls):
    async def run():
        return await asyncio.gather(*(c() for c in calls), return_exceptions=True)
    return f.c.portal.call(run)


def test_two_starts_at_once_do_not_start_one_agent_twice(acc):
    f = acc
    mgr, agent = f.c.app.state.runs, agents_of(f, "planner")[0]
    out = both(f, *[lambda: mgr.start_phase_run("demo", agent, "plan")] * 2)
    assert [x.code for x in out if isinstance(x, RunError)] == ["AGENT_BUSY"]
    assert len(runs_of(f, "planner")) == 1


def test_a_second_start_picks_an_agent_that_is_not_launching(acc):
    f = acc
    f.ok(f.post("/agents", {"role": "planner", "stage_name": "Second Planner"}), 201)
    flow = f.c.app.state.flow
    out = both(f, *[lambda: flow.start_planning("demo")] * 2)
    assert not [x for x in out if isinstance(x, BaseException)], out
    assert len({r["agent_id"] for r in runs_of(f, "planner")}) == 2


def test_a_po_agent_still_launching_is_not_restarted_by_the_dispatcher(acc):
    from moshpit.flow import acceptance
    f, release = acc, threading.Event()
    f.ok(f.post("/agents", {"role": "po-agent", "stage_name": "Second PO"}), 201)

    async def po(client, text, tools):
        await hold_open(release)
    f.script.on["po-agent"] = po
    flow, mgr = f.c.app.state.flow, f.c.app.state.runs
    with flow.conn() as c:
        acceptance.claim(c, "demo", "R-1")  # writing, with no run yet
        c.commit()
    both(f, lambda: mgr.start_phase_run("demo", agents_of(f, "po-agent")[0], "write"),
         lambda: flow.acceptance_step("demo"))
    assert len(runs_of(f, "po-agent")) == 1 and actions(f, "restarted po-agent") == []
    release.set()


# a po-agent that cannot be restarted ----------------------------------------------------------------

def test_a_po_agent_a_person_stopped_waits_and_says_so_once(acc):
    f, release = acc, threading.Event()

    async def po(client, text, tools):
        await hold_open(release)
    f.script.on["po-agent"] = po
    f.plan_and_approve_specs()
    rid = f.until(lambda: po_run_ids(f), "po-agent running")[0]
    f.ok(f.post(f"/runs/{rid}/stop"), 202)
    f.until(ended(f, "po-agent", 1), "po-agent stopped")
    for _ in range(3):
        pass_over(f)
    assert actions(f, "restarted po-agent") == []
    assert len(actions(f, WAITS)) == 1
    item = f.get("/acceptance/items/R-1").json()
    assert item["status"] == "writing" and "waits until a person starts it" in item["warning"]
    assert len(runs_of(f, "po-agent")) == 1
    release.set()


def refuse_po_starts(f):
    """A role config no start accepts (a named MCP server): refused before anything is launched."""
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE role SET mcp_servers = '[\"elsewhere\"]' WHERE project_id = 'demo' AND id = 'po-agent'")
        c.commit()


def test_a_first_start_that_is_always_refused_is_given_up_after_the_limit(acc):
    f = acc
    refuse_po_starts(f)
    f.plan_and_approve_specs()
    for _ in range(8):
        pass_over(f)
    assert len(actions(f, "scenarios not started")) == 3
    assert actions(f, "restarted po-agent") == [] and runs_of(f, "po-agent") == []


def test_a_restart_that_is_refused_is_not_written_as_restarted_and_reaches_the_limit(acc):
    f, release = acc, threading.Event()

    async def po(client, text, tools):
        await hold_open(release)
        await tools.done("could not write them", [])
    f.script.on["po-agent"] = po
    f.plan_and_approve_specs()
    f.until(lambda: po_run_ids(f), "po-agent running")
    refuse_po_starts(f)  # the config changes while the first run is up
    release.set()
    f.until(ended(f, "po-agent", 1), "po-agent run ended")
    for _ in range(8):
        pass_over(f)
    assert actions(f, "restarted po-agent") == []
    assert len(actions(f, "scenarios not started")) == 3
