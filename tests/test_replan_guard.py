"""While a replan runs, hand edits of the items it changes are refused with 409 REPLAN_RUNNING. The state is read from
the database (the replan's planner run and its proposal), so it ends by itself and survives a restart."""

import asyncio

import pytest

from moshpit.flow.service import FlowService
from moshpit.gates.errors import GateError
from tests.test_advisor import CUT, PLAN2, build, plan, proposing  # noqa: F401  (build is a fixture)

NOTE = "Remove R-2 and cancel its task."


class Replan:
    """An accepted proposal whose replan the lead starts; the planner then waits until `release()`."""

    def __init__(self, f, note=NOTE):
        self.f, self.note, self.go, self.tools, self.err, self.aid = f, note, False, None, None, None
        f.script.on["advisor"] = proposing(1)
        f.ok(f.post("/advisor", {}), 201)
        props = f.until(lambda: f.get("/inbox").json()["proposals"], "proposal")
        self.aid = props[0]["id"]

        async def lead(client, text, tools):
            if "The PO accepted advisor proposal" in text:
                try:
                    await tools.replan(self.aid, self.note)
                except GateError as e:
                    self.err = e

        async def planner(client, text, tools):
            if text.startswith("Replan for project"):
                self.tools = tools
                while not self.go:
                    await asyncio.sleep(0.02)
                await tools.done("replanned", [])
        f.script.on.update({"lead": lead, "planner": planner})
        f.ok(f.decide(self.aid, note="agreed"))

    def release(self):
        self.go = True


def begin(f, note=NOTE, wait=True):
    plan(f)
    r = Replan(f, note)
    if wait:
        f.until(lambda: r.tools is not None or r.err, "the replan started")
    return r


def probe(f, item="R-2"):
    """A hand edit of an item: its `after` list. Returns the response."""
    return f.c.put(f.p + f"/roadmap/item/{item}/after", json={"after": []})


def assert_blocked(r, aid):
    assert r.status_code == 409 and r.json()["error"]["code"] == "REPLAN_RUNNING" and aid in r.text, r.text


def test_a_replan_blocks_its_item_from_the_start_and_applied_ends_it(build):
    f = build
    r = begin(f)
    assert_blocked(probe(f), r.aid)
    asyncio.run(f.c.app.state.flow.proposal_applied("demo", "A-01", r.aid, "done"))  # while the planner still runs
    assert probe(f).status_code == 200
    r.release()


def test_a_planner_that_has_finished_ends_the_block(build):
    f = build
    r = begin(f)
    assert_blocked(probe(f), r.aid)
    r.release()
    f.until(lambda: probe(f).status_code == 200, "block ended with the planner run")


def test_a_rejected_or_withdrawn_proposal_ends_the_block(build):
    f = build
    r = begin(f)
    assert_blocked(probe(f), r.aid)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE approval SET status = 'rejected' WHERE id = ?", (r.aid,))
        c.commit()
    assert probe(f).status_code == 200


def test_a_failed_planner_run_ends_the_block(build):
    f = build
    r = begin(f)
    assert_blocked(probe(f), r.aid)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE run SET status = 'failed' WHERE project_id = 'demo' AND id = ?",
                  (f.c.app.state.flow.live_run("demo", "planner"),))
        c.commit()
    assert probe(f).status_code == 200
    r.release()


def test_a_stopped_planner_run_ends_the_block(build):
    f = build
    r = begin(f)
    assert_blocked(probe(f), r.aid)
    f.ok(f.post(f"/runs/{f.c.app.state.flow.live_run('demo', 'planner')}/stop"), 202)
    f.until(lambda: probe(f).status_code == 200, "block ended after stop")


def test_a_replan_whose_planner_cannot_start_blocks_nothing(build):
    f = build
    plan(f)

    flow = f.c.app.state.flow
    real = flow._start

    async def busy(pid, role, prompt):
        if role == "planner":
            raise GateError(409, "AGENT_BUSY", "all agents with role 'planner' are busy")
        return await real(pid, role, prompt)
    flow._start = busy
    r = Replan(f)
    f.until(lambda: r.err, "replan refused")
    assert r.err.code == "AGENT_BUSY"
    assert probe(f).status_code == 200


def test_the_block_is_read_from_the_database_so_a_restart_keeps_it(build):
    f = build
    r = begin(f)
    flow = f.c.app.state.flow
    fresh = FlowService(flow.db_path, None, lambda: None)  # a restarted server: no memory of the replan
    with fresh.conn() as c:
        with pytest.raises(GateError) as e:
            fresh.refuse_during_replan(c, "demo", "edit R-2", {"R-2"})
    assert e.value.status == 409 and e.value.code == "REPLAN_RUNNING" and r.aid in e.value.message
    r.release()


def test_the_replans_own_planner_can_still_write_the_plan_and_cancel_tasks(build):
    f = build
    r = begin(f)
    listing = next(t["id"] for t in f.get("/tasks").json()["items"] if t["title"] == "List bookings")
    res = {}

    async def go():
        res["plan"] = await r.tools.plan_write(CUT)
        res["cancel"] = await r.tools.task_cancel(listing, "R-2 is cut")
    f.c.portal.call(go)
    assert res["plan"].startswith("ok") and "cancelled" in res["cancel"]
    r.release()


def test_another_agent_cannot_write_the_plan_while_a_replan_runs(build):
    f = build
    r = begin(f)
    flow = f.c.app.state.flow
    with pytest.raises(GateError) as e:
        asyncio.run(flow.plan_write("demo", "somebody-else", PLAN2))
    assert e.value.status == 409 and e.value.code == "REPLAN_RUNNING" and r.aid in e.value.message
    r.release()


def test_only_the_items_the_replan_names_are_blocked(build):
    f = build
    r = begin(f)  # the note names R-2
    ids = {t["title"]: t["id"] for t in f.get("/tasks").json()["items"]}
    assert_blocked(probe(f, "R-2"), r.aid)
    assert probe(f, "R-1").status_code == 200
    assert_blocked(f.post(f"/tasks/{ids['List bookings']}/transition", {"to": "cancelled"}), r.aid)
    assert f.post(f"/tasks/{ids['Cancel a booking']}/transition", {"to": "cancelled"}).status_code == 200
    r.release()


def test_a_replan_that_names_no_item_blocks_every_item(build):
    f = build
    r = begin(f, note="Make it cheaper")
    assert_blocked(probe(f, "R-1"), r.aid)
    assert_blocked(probe(f, "R-2"), r.aid)
    r.release()


def test_a_replan_blocks_assign_of_its_task(build):
    f = build
    r = begin(f)
    tid = next(t["id"] for t in f.get("/tasks").json()["items"] if t["title"] == "List bookings")
    assert_blocked(f.post(f"/tasks/{tid}/assign", {}), r.aid)
    r.release()


def test_the_dispatcher_starts_no_task_of_a_replanning_item(build):
    f = build
    r = begin(f)
    flow = f.c.app.state.flow
    tids = {t["title"]: t["id"] for t in f.get("/tasks").json()["items"]}
    out = asyncio.run(flow.dispatcher.run_pass("demo"))
    started = [s["task_id"] for s in out["started"]]
    assert tids["List bookings"] not in started
    waits = {w["task_id"]: w for w in out["waiting"]}
    assert r.aid in waits[tids["List bookings"]]["reason"]
    r.release()


def test_a_direct_task_cannot_be_added_to_a_replanning_item(build):
    f = build
    r = begin(f)
    blocked = f.post("/tasks", {"title": "Extra", "item_id": "R-2"})
    assert_blocked(blocked, r.aid)
    assert f.post("/tasks", {"title": "Extra", "item_id": "R-1"}).status_code == 201
    r.release()


def test_a_decision_of_the_proposal_shows_its_replan_and_cannot_be_overridden(build):
    f = build
    r = begin(f)
    flow = f.c.app.state.flow
    with flow.conn() as c:
        d = flow._add_decision(c, flow.project(c, "demo"), "Which list?", "The short one", by="human",
                               asked_by="lead", approval_id=r.aid)
        c.commit()
    shown = next(x for x in f.get("/inbox").json()["decisions"] if x["id"] == d["id"])
    assert shown["replan"] == r.aid
    assert next(x for x in f.get("/decisions").json()["items"] if x["id"] == d["id"])["replan"] == r.aid
    assert_blocked(f.post(f"/decisions/{d['id']}/override", {"answer": "The long one"}), r.aid)
    r.release()
    f.until(lambda: not flow.live_run("demo", "planner"), "planner ended")
    asyncio.run(flow.proposal_applied("demo", "A-01", r.aid, "done"))
    assert f.post(f"/decisions/{d['id']}/override", {"answer": "The long one"}).status_code == 201
