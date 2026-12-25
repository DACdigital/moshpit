"""A run without a task ends when its turn's work is over, no agent is started twice, and a po-agent that a person
stopped or that cannot start is not restarted on every dispatcher pass."""

import asyncio
import threading

import pytest

from moshpit import stops
from moshpit.runs.manager import RunError
from tests.test_acceptance import acc, po_run_ids, scenario_gates  # noqa: F401  (acc is a fixture)
from tests.flow_env import PLAN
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
    f.c.app.state.runs.idle_nudge = True  # the test server starts with nudges off

    async def po(client, text, tools):
        prompts.append(text)
    f.script.on["po-agent"] = po
    f.plan_and_approve_specs()
    assert f.until(ended(f, "po-agent", 1), "po-agent run ended")[0]["status"] == "finished"
    assert len(prompts) == 2 and "moshpit_scenarios_write" in prompts[1]


def test_a_po_agent_that_writes_after_the_nudge_gets_its_gate(acc):
    f, prompts = acc, []
    f.c.app.state.runs.idle_nudge = True  # the test server starts with nudges off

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
    f.c.app.state.runs.idle_nudge = True  # the test server starts with nudges off

    async def po(client, text, tools):
        return None
    f.script.on["po-agent"] = po
    f.plan_and_approve_specs()
    for n in (1, 2, 3, 4):
        f.until(ended(f, "po-agent", n), f"po-agent run {n} ended")
        pass_over(f)
    pass_over(f)
    assert len(runs_of(f, "po-agent")) == 4 and len(actions(f, "restarted po-agent")) == 3


@pytest.mark.parametrize("role", ["planner", "po-agent"])
def test_a_run_that_waits_for_an_answer_from_a_person_stays(acc, role):
    f, asked = acc, []
    f.c.app.state.runs.idle_nudge = True

    async def ask(client, text, tools):
        if not asked:
            if role == "planner":
                await tools.plan_write(PLAN)
            asked.append(await tools.ask_po("Which colour?", "An invented toy.", ["Red", "Blue"], "Red", True))
    f.script.on[role] = ask
    if role == "planner":
        f.ok(f.post("/planning/start"), 201)
    else:
        f.plan_and_approve_specs()
    f.until(lambda: asked and f.sql("SELECT 1 FROM agent WHERE role_id = ? AND status = 'paused'", role), "waits")
    assert [r["status"] for r in runs_of(f, role)] == ["running"]


def test_a_note_sent_while_the_planner_run_is_closing_reaches_the_next_planner(acc):
    f, release, closing, prompts = acc, threading.Event(), [], []

    async def planner(client, text, tools):
        prompts.append(text)
        if len(prompts) == 1:
            disconnect = client.disconnect

            async def slow():
                closing.append(True)
                await hold_open(release)
                await disconnect()
            client.disconnect = slow
        await tools.plan_write(PLAN)
    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    f.until(lambda: closing, "the planner run is closing")
    gate = f.until(lambda: f.approvals("spec"), "spec gate")[0]
    rid = runs_of(f, "planner")[0]["id"]
    assert f.post(f"/runs/{rid}/messages", {"text": "too late"}).status_code == 409
    f.ok(f.decide(gate["id"], "reject", note="say what x is"))
    release.set()
    f.until(lambda: len(prompts) == 2, "the next planner")
    assert "say what x is" in prompts[1]


def test_a_note_for_a_planner_that_is_still_waiting_to_start_is_not_lost(acc):
    f, release, prompts, holding = acc, threading.Event(), [], []

    async def planner(client, text, tools):
        prompts.append(text)
        await tools.plan_write(PLAN)

    async def holder(client, text, tools):
        holding.append(True)
        await hold_open(release)
    f.script.on.update({"planner": planner, "advisor": holder})
    f.ok(f.post("/planning/start"), 201)
    gate = f.until(lambda: f.approvals("spec"), "spec gate")[0]
    f.until(ended(f, "planner", 1), "planner run ended")
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET max_parallel_agents = 1 WHERE id = 'demo'")
        c.commit()
    f.ok(f.post("/advisor", {}), 201)
    f.until(lambda: holding, "the only slot is taken")
    f.ok(f.post("/planning/start"), 201)  # queued
    f.ok(f.decide(gate["id"], "reject", note="say what x is"))
    release.set()
    f.ok(f.post(f"/runs/{runs_of(f, 'advisor')[0]['id']}/stop"), 202)  # the slot is free again
    f.until(lambda: any("say what x is" in p for p in prompts), "the note reached a planner")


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
    f.ok(f.post(f"/runs/{rid}/resume", {}))
    f.until(lambda: f.get("/acceptance/items/R-1").json()["warning"] is None, "no warning once a person started it")


def test_a_stalled_item_with_no_po_agent_left_is_skipped(acc):
    from moshpit.flow import acceptance
    f = acc
    with f.c.app.state.flow.conn() as c:
        acceptance.claim(c, "demo", "R-1")
        c.execute("UPDATE agent SET def_status = 'retired' WHERE project_id = 'demo' AND role_id = 'po-agent'")
        c.commit()
    pass_over(f)
    assert f.get("/acceptance/items/R-1").json()["status"] == "skipped"
    assert actions(f, "restarted po-agent") == []


def test_one_refusal_below_the_limit_is_not_shown_as_given_up(acc):
    from moshpit import audit
    from moshpit.flow import acceptance
    f = acc
    with f.c.app.state.flow.conn() as c:
        acceptance.claim(c, "demo", "R-1")
        audit.record(c, "demo", "scenarios not started", "scenarios", "R-1", {"code": "BROKEN"}, actor_type="moshpit",
                     actor_id="moshpit")
        c.commit()
    assert f.get("/acceptance/items/R-1").json()["warning"] is None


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
    item = f.get("/acceptance/items/R-1").json()
    assert item["status"] == "writing" and "UNKNOWN_MCP_SERVER" in item["warning"]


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


# nothing a person sent is lost ----------------------------------------------------------------------

BATCH = [{"question": "Which colour?", "why": "An invented toy.", "suggested_answer": "Red"}]


def open_questions(f):
    return [a for a in f.approvals("question") + f.approvals("stuck")
            if a["gate"] == "question" or a["payload"].get("number")]


def asking_planner(f, way):
    """A planner that asks without waiting, saves the plan and so ends. Returns the prompts of all planners."""
    prompts = []

    async def planner(client, text, tools):
        prompts.append(text)
        if len(prompts) == 1:
            if way == "batch":
                await tools.ask_batch(BATCH)
            else:
                await tools.ask_po("Which colour?", "An invented toy.", ["Red", "Blue"], "Red", False)
        await tools.plan_write(PLAN)
    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    f.until(ended(f, "planner", 1), "planner run ended")
    return prompts


def got(prompts, text):
    """How often any planner was told `text`."""
    return sum(p.count(text) for p in prompts)


@pytest.mark.parametrize("way, message", [("ask_po", "Answer: Blue, please"), ("batch", "(Which colour?): Blue, please")],
                         ids=["ask_po", "batch"])
def test_an_answer_that_comes_after_the_planner_ended_reaches_the_next_planner(acc, way, message):
    f = acc
    prompts = asking_planner(f, way)
    f.ok(f.decide(open_questions(f)[0]["id"], "answer", answer="Blue, please"))
    f.until(lambda: got(prompts, message), "the next planner has the answer")


def test_a_changed_answer_reaches_a_planner_too(acc):
    f = acc
    prompts = asking_planner(f, "ask_po")
    f.ok(f.decide(open_questions(f)[0]["id"], "answer", answer="Blue, please"))
    f.until(lambda: got(prompts, "Blue, please"), "the first answer")
    did = f.get("/inbox").json()["decisions"][0]["id"]
    f.ok(f.post(f"/decisions/{did}/override", {"answer": "Green instead"}), 201)
    f.until(lambda: got(prompts, "New answer (") and "Green instead" in prompts[-1], "the changed answer")


def held_slot(f):
    """One slot, taken by an advisor run that never ends. Returns the function that frees it."""
    release = threading.Event()

    async def holder(client, text, tools):
        await hold_open(release)
    f.script.on["advisor"] = holder
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET max_parallel_agents = 1 WHERE id = 'demo'")
        c.commit()
    f.ok(f.post("/advisor", {}), 201)

    def free():
        release.set()
        f.ok(f.post(f"/runs/{runs_of(f, 'advisor')[0]['id']}/stop"), 202)
    return free


def kept(f):
    return f.sql("SELECT args FROM held_step WHERE step = 'planner_note'")


def two_rejections_while_the_slot_is_taken(f):
    """Two answers for planners that cannot start: the first goes into the queued planner, the second waits."""
    prompts = []

    async def planner(client, text, tools):
        prompts.append(text)
        if len(prompts) == 1:
            await tools.ask_batch([{**BATCH[0]}, {**BATCH[0], "question": "Which size?"}])
        await tools.plan_write(PLAN)
    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    f.until(ended(f, "planner", 1), "planner run ended")
    free = held_slot(f)
    for q, answer in zip(sorted(open_questions(f), key=lambda a: a["payload"]["number"]), ("NOTE-ONE", "NOTE-TWO"), strict=True):
        f.ok(f.decide(q["id"], "answer", answer=answer))
    f.until(lambda: len(kept(f)) == 2, "both are kept")
    return prompts, free


def test_notes_wait_for_a_free_slot_for_any_length_of_time_and_reach_one_planner_once(acc):
    f = acc
    f.ok(f.post("/agents", {"role": "planner", "stage_name": "Second Planner"}), 201)
    f.c.app.state.flow.max_tries = 1  # no retry loop may stand between a note and its planner
    prompts, free = two_rejections_while_the_slot_is_taken(f)
    for _ in range(3):
        f.c.portal.call(f.c.app.state.flow.drain_start_queue)
    assert len(prompts) == 1 and len(f.c.app.state.runs.queue) == 1  # one planner waits, not one per note or try
    free()
    f.until(lambda: got(prompts, "(Which colour?): NOTE-ONE") and got(prompts, "(Which size?): NOTE-TWO") and not kept(f), "both delivered")
    f.c.portal.call(f.c.app.state.flow.drain_start_queue)
    assert got(prompts, "(Which colour?): NOTE-ONE") == 1 and got(prompts, "(Which size?): NOTE-TWO") == 1


def test_a_note_in_a_queued_planner_that_a_kill_drops_is_kept_for_the_next_one(acc):
    f = acc
    prompts, free = two_rejections_while_the_slot_is_taken(f)
    f.c.portal.call(f.c.app.state.runs.kill_all)
    assert len(kept(f)) == 2 and len(prompts) == 1
    free_slot = [r for r in runs_of(f, "advisor") if r["status"] == "running"]
    assert free_slot == []
    for _ in range(4):
        f.c.portal.call(f.c.app.state.flow.drain_start_queue)
    assert actions(f, "planner note kept") == []  # a Kill is not a failed start: the note waits, however long
    f.ok(f.post("/planning/start"), 201)  # the person's own start
    f.until(lambda: got(prompts, "(Which colour?): NOTE-ONE") and got(prompts, "(Which size?): NOTE-TWO") and not kept(f), "both delivered")


def test_a_refused_planner_start_keeps_the_note_and_says_so_and_stops_trying(acc):
    f = acc
    prompts = asking_planner(f, "batch")
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE role SET mcp_servers = '[\"elsewhere\"]' WHERE project_id = 'demo' AND id = 'planner'")
        c.commit()
    f.ok(f.decide(open_questions(f)[0]["id"], "answer", answer="Blue, please"))
    f.until(lambda: actions(f, "planner note kept"), "said")
    for _ in range(8):
        f.c.portal.call(f.c.app.state.flow.drain_start_queue)
    assert len(actions(f, "planner note kept")) == 3 and len(kept(f)) == 1 and len(prompts) == 1


def saved_then_told(f, second_turn):
    """A planner that saves the plan, gets the rejection of its spec in the same turn, then does `second_turn`."""
    f.c.app.state.runs.idle_nudge = True
    prompts, go = [], threading.Event()

    async def planner(client, text, tools):
        prompts.append(text)
        if len(prompts) == 1:
            await tools.plan_write(PLAN)
            await hold_open(go)
        else:
            await second_turn(client, text, tools)
    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    gate = f.until(lambda: f.approvals("spec"), "spec gate")[0]
    f.ok(f.decide(gate["id"], "reject", note="say what x is"))
    f.until(lambda: kept(f), "the note waits for the turn end")
    go.set()
    return prompts


def test_a_planner_that_got_a_note_and_saved_nothing_is_nudged_and_ends_saying_so(acc):
    f = acc

    async def nothing(client, text, tools):
        return None
    prompts = saved_then_told(f, nothing)
    f.until(ended(f, "planner", 1), "planner run ended")
    assert len(prompts) == 3 and "say what x is" in prompts[1] and "moshpit_plan_write" in prompts[2]
    assert len(actions(f, "planner ended without a new plan")) == 1


def test_a_planner_that_saves_after_the_note_ends_without_a_nudge(acc):
    f = acc

    async def save(client, text, tools):
        await tools.plan_write(PLAN)
    prompts = saved_then_told(f, save)
    f.until(ended(f, "planner", 1), "planner run ended")
    assert len(prompts) == 2 and actions(f, "planner ended without a new plan") == []


def test_a_redirect_of_a_planner_that_saved_the_plan_is_delivered(acc):
    f, prompts = acc, []

    async def planner(client, text, tools):
        prompts.append(text)
        if len(prompts) == 1:
            cut = asyncio.Event()
            interrupt = client.interrupt

            async def slow():  # the turn ends before the interrupt returns
                cut.set()
                await asyncio.sleep(0.3)
                await interrupt()
            client.interrupt = slow
            await tools.plan_write(PLAN)
            await cut.wait()
        else:
            await tools.plan_write(PLAN)
    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    f.until(lambda: f.approvals("spec"), "the plan is saved")
    rid = runs_of(f, "planner")[0]["id"]
    f.ok(f.post(f"/runs/{rid}/redirect", {"text": "do B instead"}))
    f.until(lambda: len(prompts) == 2 and "do B instead" in prompts[1], "delivered")


def test_a_closing_po_agent_run_refuses_a_message(acc):
    f, release, closing = acc, threading.Event(), []
    f.c.app.state.runs.idle_nudge = True

    async def po(client, text, tools):
        if not closing:
            disconnect = client.disconnect

            async def slow():
                closing.append(True)
                await hold_open(release)
                await disconnect()
            client.disconnect = slow
    f.script.on["po-agent"] = po
    f.plan_and_approve_specs()
    f.until(lambda: closing, "the po-agent run is closing")
    rid = runs_of(f, "po-agent")[0]["id"]
    assert f.post(f"/runs/{rid}/messages", {"text": "too late"}).status_code == 409
    release.set()


def test_a_planner_that_keeps_failing_to_start_is_not_started_for_ever(acc, monkeypatch):
    f = acc
    prompts = asking_planner(f, "batch")

    async def broken(*a, **k):
        raise RuntimeError("the agent program does not start")
    monkeypatch.setattr(f.c.app.state.runs.adapter, "start", broken)
    f.ok(f.decide(open_questions(f)[0]["id"], "answer", answer="Blue, please"))
    f.until(lambda: len(runs_of(f, "planner")) >= 4, "three starts were tried")
    for _ in range(4):
        f.c.portal.call(f.c.app.state.flow.drain_start_queue)
    assert len(runs_of(f, "planner")) == 4 and len(kept(f)) == 1 and len(prompts) == 1


def test_a_delivery_that_breaks_keeps_the_note_and_breaks_nothing_else(acc, monkeypatch):
    f = acc
    prompts = asking_planner(f, "batch")
    flow = f.c.app.state.flow

    async def broken(*a, **k):
        raise RuntimeError("broken")
    monkeypatch.setattr(flow, "start_planning", broken)
    with flow.conn() as c:
        stops.keep(c, "demo", "planner_note", ["demo", "KEPT-NOTE"])
        c.commit()
    f.c.portal.call(flow.drain_start_queue)  # does not raise
    assert len(kept(f)) == 1 and len(prompts) == 1


def test_a_delivery_that_breaks_at_the_turn_end_does_not_keep_the_planner_run_open(acc, monkeypatch):
    f = acc

    async def broken(*a, **k):
        raise RuntimeError("broken")
    monkeypatch.setattr(f.c.app.state.flow, "deliver_planner_notes", broken)
    asking_planner(f, "batch")
    assert [r["status"] for r in runs_of(f, "planner")] == ["completed"]


def working_planner(f):
    """A planner in the middle of its first turn. Returns the prompts and the event that ends that turn."""
    prompts, go = [], threading.Event()

    async def planner(client, text, tools):
        prompts.append(text)
        if len(prompts) == 1:
            await hold_open(go)
    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    mgr = f.c.app.state.runs
    rid = f.until(lambda: runs_of(f, "planner"), "planner started")[0]["id"]
    f.until(lambda: prompts, "in its turn")
    return prompts, go, mgr, rid


def test_a_redirect_is_sent_when_the_interrupt_leaves_no_turn_end_behind(acc, monkeypatch):
    f = acc
    prompts, go, mgr, rid = working_planner(f)
    sent = []

    async def silent(handle):
        mgr.live[("demo", rid)].turn_active = False

    async def send(handle, text):
        sent.append(text)
    monkeypatch.setattr(mgr.adapter, "interrupt", silent)
    monkeypatch.setattr(mgr.adapter, "send", send)
    f.c.portal.call(mgr.redirect, "demo", rid, "do B instead")
    assert sent == ["do B instead"] and mgr.outbox("demo", rid) == []
    go.set()


def test_a_redirect_whose_interrupt_fails_sends_nothing_later(acc, monkeypatch):
    f = acc
    prompts, go, mgr, rid = working_planner(f)

    async def broken(*a, **k):
        raise RuntimeError("no interrupt")
    monkeypatch.setattr(mgr.adapter, "interrupt", broken)
    with pytest.raises(RuntimeError):
        f.c.portal.call(mgr.redirect, "demo", rid, "do B instead")
    assert mgr.outbox("demo", rid) == []
    go.set()
    f.until(lambda: not mgr.turn_active("demo", rid), "the turn ended")
    assert len(prompts) == 1


# the way back ---------------------------------------------------------------------------------------

UI = {"Sec-Fetch-Site": "same-origin"}



def retry(f, headers=UI):
    return f.c.post(f"{f.p}/acceptance/items/R-1/retry", headers={"Host": "127.0.0.1", **headers})


def given_up(f):
    """The po-agent's start is refused until the restarts are used up."""
    refuse_po_starts(f)
    f.plan_and_approve_specs()
    for _ in range(4):
        pass_over(f)


def accept_po_starts(f):
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE role SET mcp_servers = '[]' WHERE project_id = 'demo' AND id = 'po-agent'")
        c.commit()


def test_after_the_config_is_fixed_try_again_starts_the_po_agent(acc):
    f = acc
    given_up(f)
    assert "Press Try again" in f.get("/acceptance/items/R-1").json()["warning"]
    accept_po_starts(f)
    f.ok(retry(f), 202)
    f.until(lambda: scenario_gates(f), "the gate opens")


def test_try_again_reports_a_start_that_is_still_refused(acc):
    f = acc
    given_up(f)
    r = retry(f)
    assert r.status_code == 409 and r.json()["error"]["code"] == "UNKNOWN_MCP_SERVER"


@pytest.mark.parametrize("headers", [{}, {"Origin": "http://elsewhere.example"}, {"Sec-Fetch-Site": "cross-site"}],
                         ids=["a program", "another page", "cross site"])
def test_only_the_moshpit_ui_may_try_again(acc, headers):
    f = acc
    given_up(f)
    accept_po_starts(f)
    assert retry(f, headers).status_code == 403
    assert runs_of(f, "po-agent") == []


def test_try_again_lifts_a_persons_own_stop(acc):
    f, release, runs = acc, threading.Event(), []

    async def po(client, text, tools):
        runs.append(text)
        if len(runs) == 1:
            await hold_open(release)
        else:
            await tools.scenarios_write("R-1", f.scenarios, None)
    f.script.on["po-agent"] = po
    f.plan_and_approve_specs()
    rid = f.until(lambda: po_run_ids(f), "po-agent running")[0]
    f.ok(f.post(f"/runs/{rid}/stop"), 202)
    f.until(ended(f, "po-agent", 1), "stopped")
    pass_over(f)
    f.ok(retry(f), 202)
    f.until(lambda: scenario_gates(f), "the gate opens")
    release.set()


def test_try_again_is_refused_while_nothing_waits_or_a_po_agent_runs(acc):
    f, release = acc, threading.Event()

    async def po(client, text, tools):
        await hold_open(release)
    f.script.on["po-agent"] = po
    assert retry(f).json()["error"]["code"] == "NOT_WAITING"
    f.plan_and_approve_specs()
    f.until(lambda: po_run_ids(f), "po-agent running")
    assert retry(f).json()["error"]["code"] == "AGENT_BUSY"
    release.set()


def test_the_restart_limit_is_shown_once_with_the_way_back(acc):
    f = acc

    async def po(client, text, tools):
        return None
    f.c.app.state.runs.idle_nudge = True
    f.script.on["po-agent"] = po
    f.plan_and_approve_specs()
    for n in (1, 2, 3, 4):
        f.until(ended(f, "po-agent", n), f"po-agent run {n} ended")
        pass_over(f)
    pass_over(f)
    warning = f.get("/acceptance/items/R-1").json()["warning"]
    assert "restarted 3 times" in warning and "Press Try again" in warning
    assert len(actions(f, "po-agent gave up")) == 1
