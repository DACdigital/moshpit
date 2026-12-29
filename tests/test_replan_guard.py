"""While a replan runs, hand edits of the items it changes are refused with 409 REPLAN_RUNNING. The state is read from
the database (the replan's planner run and its proposal), so it ends by itself and survives a restart."""

import asyncio
import threading
from pathlib import Path

import pytest
import yaml

from moshpit.flow.service import FlowService
from moshpit.gates.errors import GateError
from tests import waiting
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


PLAN3 = {"milestones": PLAN2["milestones"] + [{"id": "M2", "name": "Later", "items": [
    {"id": "R-3", "title": "Report", "spec": "Context: an invented booking toy.\n\n1. A report is shown.",
     "tasks": [{"title": "Show a report", "owns": ["show_a_report.py"], "description": "Write report.py.", "role": "backend-dev"}]},
]}]}


def recorded(f) -> bool:
    flow = f.c.app.state.flow
    with flow.conn() as c:
        return flow.replan_state(c, "demo") is not None


def begin(f, note=NOTE, wait=True, doc=PLAN2):
    plan(f, doc)
    r = Replan(f, note)
    if wait:
        # The planner has its tools a moment before moshpit records the replan, and only a recorded one blocks.
        f.until(lambda: r.err or (r.tools is not None and recorded(f)), "the replan started")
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
    f.c.portal.call(f.c.app.state.flow.proposal_applied, "demo", "A-01", r.aid, "done")  # while the planner still runs
    assert probe(f).status_code == 200
    r.release()


def _planner_agent(f):
    with f.c.app.state.flow.conn() as c:
        return c.execute("SELECT id FROM agent WHERE project_id = 'demo' AND role_id = 'planner'").fetchone()["id"]


def _end_of_run_watch(f):
    """Subscribe to the bus now; the returned `wait()` blocks until the planner agent's terminal event. The run
    manager commits the run row `finished` and then publishes that event, so one probe after the wait reads the
    end. Waiting on the bus, bounded by tests/waiting, replaces polling the database every 10 ms."""
    agent_id = _planner_agent(f)
    bus = f.c.app.state.bus

    async def subscribe():
        return bus.subscribe()
    q = f.c.portal.call(subscribe)

    def is_end(ev):
        return (ev["kind"] == "agent" and ev.get("agent_id") == agent_id
                and ev["fields"].get("status") in ("done", "failed", "stopped"))

    def wait():
        try:
            f.c.portal.call(lambda: waiting.until_event(q, is_end, "the planner run end event"))
        finally:
            bus.unsubscribe(q)
    return wait


def _release_and_wait_for_the_run_end(f, r):
    wait = _end_of_run_watch(f)
    r.release()
    wait()


def test_a_planner_that_has_finished_ends_the_block(build):
    f = build
    r = begin(f)
    assert_blocked(probe(f), r.aid)
    _release_and_wait_for_the_run_end(f, r)
    assert probe(f).status_code == 200  # the planner run is over, so the block is over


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
    wait = _end_of_run_watch(f)
    f.ok(f.post(f"/runs/{f.c.app.state.flow.live_run('demo', 'planner')}/stop"), 202)
    wait()
    assert probe(f).status_code == 200, "block ended after stop"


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
    with flow.conn() as c:
        last = c.execute("SELECT action FROM audit_event WHERE project_id = 'demo' AND action LIKE 'replan%'"
                         " ORDER BY id DESC LIMIT 1").fetchone()
    assert last["action"] == "replan not started"  # the failed start is recorded, and that is what ends the block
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
    assert_blocked(f.post(f"/tasks/{listing}/transition", {"to": "cancelled"}), r.aid)  # a hand cancel is refused, the planner's is not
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
        f.c.portal.call(flow.plan_write, "demo", "somebody-else", PLAN2)
    assert e.value.status == 409 and e.value.code == "REPLAN_RUNNING" and r.aid in e.value.message
    r.release()


def test_only_the_items_the_replan_names_are_blocked(build):
    f = build
    r = begin(f)  # the note names R-2
    ids = {t["title"]: t["id"] for t in f.get("/tasks").json()["items"]}
    assert_blocked(probe(f, "R-2"), r.aid)
    before = _order_state(f)
    moved = f.c.put(f.p + "/roadmap/item/R-1/after", json={"after": ["R-2"]})  # a real change: R-1 now waits for R-2
    assert moved.status_code == 200, moved.text
    rows, yaml_text, head = _order_state(f)
    assert rows != before[0] and ("R-1", '["R-2"]') in rows, rows
    items = {i["id"]: i for m in yaml.safe_load(yaml_text)["milestones"] for i in m["items"]}
    assert items["R-1"]["after"] == ["R-2"] and "after" not in items["R-2"]  # roadmap.yaml holds the new order too
    assert yaml_text != before[1] and head != before[2]  # and it was committed
    assert_blocked(f.post(f"/tasks/{ids['List bookings']}/transition", {"to": "cancelled"}), r.aid)
    assert f.post(f"/tasks/{ids['Cancel a booking']}/transition", {"to": "cancelled"}).status_code == 200
    r.release()


def _order_state(f):
    """What a reorder would change: the database holds, roadmap.yaml and the repo head."""
    from moshpit.flow.gitio import git

    with f.c.app.state.flow.conn() as c:
        rows = [tuple(r) for r in c.execute("SELECT id, after_items FROM roadmap_item ORDER BY id")]
        rows += [tuple(r) for r in c.execute("SELECT id, after_items FROM milestone ORDER BY id")]
        repo = c.execute("SELECT repo_path FROM project WHERE id = 'demo'").fetchone()[0]
    yaml_text = (Path(repo) / ".moshpit" / "roadmap.yaml").read_text()
    return rows, yaml_text, git(repo, "rev-parse", "HEAD").stdout.strip()


@pytest.mark.parametrize("kind,target", [("item", "R-2"), ("milestone", "M1")])
def test_a_reorder_of_a_blocked_item_or_its_milestone_is_refused_and_changes_nothing(build, kind, target):
    f = build
    r = begin(f, doc=PLAN3)  # the note names R-2, which is in milestone M1; R-3 is in M2
    before = _order_state(f)
    blocked = f.c.put(f.p + f"/roadmap/{kind}/{target}/after", json={"after": ["R-3"]})
    assert_blocked(blocked, r.aid)
    assert "R-2" in blocked.text
    assert _order_state(f) == before
    r.release()


def test_a_reorder_of_an_item_of_another_milestone_is_not_blocked_by_the_replan(build):
    f = build
    r = begin(f, doc=PLAN3)  # the note names R-2, which is in M1; R-3 is in M2
    assert_blocked(f.c.put(f.p + "/roadmap/milestone/M1/after", json={"after": ["R-3"]}), r.aid)
    ok = f.c.put(f.p + "/roadmap/milestone/M2/after", json={"after": ["R-1"]})
    assert ok.status_code == 200, ok.text
    r.release()


# the reorder when no replan runs, and when one starts between the request and the write ---------------------------


def _hold_replan_back(f, r):
    """The replan exists but its proposal is not approved yet, so none runs. Returns a function that starts it."""
    flow = f.c.app.state.flow

    def set_status(status):
        with flow.conn() as c:
            c.execute("UPDATE approval SET status = ? WHERE id = ?", (status, r.aid))
            c.commit()
    set_status("open")
    return lambda: set_status("approved")


def _before_begin_write(monkeypatch, hook):
    """Run `hook` once, in the request, just before the reorder takes the database write lock."""
    from moshpit import db

    real, fired = db.begin_write, []

    def begin_write(conn):
        if not fired:
            fired.append(1)
            hook()
        real(conn)
    monkeypatch.setattr(db, "begin_write", begin_write)
    return fired


@pytest.mark.parametrize("kind,target", [("item", "R-2"), ("milestone", "M1")])
def test_a_replan_that_starts_between_the_request_and_the_write_refuses_and_changes_nothing(build, monkeypatch, kind, target):
    f = build
    r = begin(f, doc=PLAN3)
    start = _hold_replan_back(f, r)
    before = _order_state(f)
    fired = _before_begin_write(monkeypatch, start)  # the replan starts after the route began, before the write lock
    res = f.c.put(f.p + f"/roadmap/{kind}/{target}/after", json={"after": ["R-3"]})
    assert fired
    assert_blocked(res, r.aid)
    assert _order_state(f) == before
    r.release()


def test_the_replan_check_of_a_reorder_runs_inside_the_write_transaction(build, monkeypatch):
    f = build
    r = begin(f, doc=PLAN3)
    start = _hold_replan_back(f, r)
    flow = f.c.app.state.flow
    seen = []
    real = flow.refuse_during_replan

    def spy(c, pid, what, items=None):
        seen.append(c.in_transaction)
        return real(c, pid, what, items)
    monkeypatch.setattr(flow, "refuse_during_replan", spy)
    start()
    assert_blocked(f.c.put(f.p + "/roadmap/item/R-2/after", json={"after": ["R-3"]}), r.aid)
    assert seen == [True]  # the database write lock was held when the replan state was read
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
    out = f.c.portal.call(flow.dispatcher.run_pass, "demo")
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
    f.c.portal.call(flow.proposal_applied, "demo", "A-01", r.aid, "done")
    assert f.post(f"/decisions/{d['id']}/override", {"answer": "The long one"}).status_code == 201


# the window between the `replan started` row and the `replan run` row ----------------------------------------------


def gated_replan(f):
    """A replan whose planner start waits (no `replan run` row yet). `.open()` fails the start like a busy agent."""
    plan(f)
    flow = f.c.app.state.flow
    real = flow._start
    state = {"go": False}

    async def slow(pid, role, prompt):
        if role == "planner":
            while not state["go"]:
                await asyncio.sleep(0.02)
            raise GateError(409, "AGENT_BUSY", "all agents with role 'planner' are busy")
        return await real(pid, role, prompt)
    flow._start = slow
    r = Replan(f)

    def started():
        with flow.conn() as c:
            return c.execute("SELECT detail FROM audit_event WHERE action = 'started replan'").fetchone()
    f.until(started, "replan started row")
    with flow.conn() as c:
        planner = c.execute("SELECT id FROM agent WHERE project_id = 'demo' AND role_id = 'planner'").fetchone()["id"]
    r.fail_start = lambda: state.update(go=True)
    r.planner = planner
    return r


def has_row(f, action):
    with f.c.app.state.flow.conn() as c:
        return c.execute("SELECT 1 FROM audit_event WHERE action = ?", (action,)).fetchone() is not None


def cancel(f, agent, title="List bookings"):
    tid = next(t["id"] for t in f.get("/tasks").json()["items"] if t["title"] == title)
    return f.c.portal.call(f.c.app.state.flow.task_cancel, "demo", agent, tid, "cut")


def test_the_planner_can_cancel_a_task_before_its_run_row_is_written(build):
    f = build
    r = gated_replan(f)
    assert cancel(f, r.planner).startswith("ok")  # after `replan started`, before `replan run`
    r.fail_start()
    f.until(lambda: has_row(f, "replan not started"), "replan not started row")
    with pytest.raises(GateError) as e:
        cancel(f, r.planner, "Cancel a booking")
    assert e.value.status == 409 and e.value.code == "NO_REPLAN"


def audit_row(f, action, aid, detail="{}", ts=None):
    from moshpit import db
    with f.c.app.state.flow.conn() as c:
        c.execute("INSERT INTO audit_event (uid, project_id, ts, actor_type, actor_id, action, object_type, object_id,"
                  " detail, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (db.new_uid(), "demo", ts or db.now(), "agent", "lead", action, "approval", aid, detail, ts or db.now()))
        c.commit()


def ended_replan(f):
    """An approved proposal whose replan run is over: only a hand-written `replan started` row opens a window."""
    plan(f)
    r = Replan(f)
    f.until(lambda: r.tools is not None, "planner started")
    r.release()
    f.until(lambda: not f.c.app.state.flow.live_run("demo", "planner"), "planner ended")
    with f.c.app.state.flow.conn() as c:
        agent = c.execute("SELECT id FROM agent WHERE project_id = 'demo' AND role_id = 'planner'").fetchone()["id"]
    return r, agent


def test_another_planner_cannot_cancel_during_the_window(build):
    f = build
    r = gated_replan(f)
    with pytest.raises(GateError) as e:
        cancel(f, "another-planner")
    assert e.value.code == "NO_REPLAN"
    assert cancel(f, r.planner).startswith("ok")
    r.fail_start()


def test_a_started_row_without_a_planner_opens_no_window(build):
    f = build
    r, agent = ended_replan(f)
    audit_row(f, "started replan", r.aid, '{"note": "x"}')  # written before the planner was named
    with pytest.raises(GateError) as e:
        cancel(f, agent)
    assert e.value.code == "NO_REPLAN"


def test_a_started_row_older_than_the_limit_opens_no_window(build):
    from datetime import UTC, datetime, timedelta

    from moshpit.flow import replan
    f = build
    r, agent = ended_replan(f)
    detail = f'{{"planner": "{agent}"}}'
    old = (datetime.now(UTC) - timedelta(seconds=replan.START_LIMIT_S + 30)).isoformat(timespec="seconds")
    audit_row(f, "started replan", r.aid, detail, ts=old)
    with pytest.raises(GateError) as e:
        cancel(f, agent)
    assert e.value.code == "NO_REPLAN"
    audit_row(f, "started replan", r.aid, detail)  # a fresh one opens it
    assert cancel(f, agent).startswith("ok")


def test_a_cancelled_start_writes_replan_not_started(build):
    f = build
    r, agent = ended_replan(f)
    flow = f.c.app.state.flow

    async def cancelled(pid, role, prompt):
        raise asyncio.CancelledError
    flow._start = cancelled

    async def cancelled_replan():  # asserted on the loop: through the portal the cancel arrives as another error
        with pytest.raises(asyncio.CancelledError):
            await flow.replan("demo", "lead", r.aid, NOTE)
    f.c.portal.call(cancelled_replan)
    with flow.conn() as c:
        last = c.execute("SELECT action FROM audit_event WHERE project_id = 'demo' AND action LIKE 'replan%'"
                         " ORDER BY id DESC LIMIT 1").fetchone()
    assert last["action"] == "replan not started"
    with pytest.raises(GateError):
        cancel(f, agent)


def test_one_dispatcher_pass_reads_the_replan_state_once(build):
    f = build
    r = begin(f)
    flow = f.c.app.state.flow
    calls = []
    real = flow.replan_state
    flow.replan_state = lambda c, pid: (calls.append(1), real(c, pid))[1]
    out = f.c.portal.call(flow.dispatcher.run_pass, "demo")
    assert len(out["started"]) + len(out["waiting"]) >= 2
    assert len(calls) == 1
    r.release()


def test_a_resumed_replan_planner_blocks_its_item_again(build):
    f = build
    r = begin(f)
    _release_and_wait_for_the_run_end(f, r)
    assert probe(f).status_code == 200
    run_id = f.sql("SELECT id FROM run WHERE project_id = 'demo' AND agent_id = ? ORDER BY rowid DESC", _planner_agent(f))[0]["id"]
    release = threading.Event()

    async def planner(client, text, tools):
        await waiting.hold_open(release)
        await tools.done("replanned", [])
    f.script.on["planner"] = planner
    f.c.portal.call(lambda: f.c.app.state.flow.get_mgr().resume_run("demo", run_id, manual=True))

    assert_blocked(probe(f), r.aid)
    release.set()
