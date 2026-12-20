"""The start queue: an agent start the flow makes is never lost when it is refused as busy.

Real app, real run manager, scripted agents. A refused start (task busy, agent busy, no agent) is kept in the
database and made again when a run ends, at server start, when an agent is added, and right after it was queued
while nothing is live. Nothing here waits on a timer.
"""

import threading

import pytest

from tests.flow_env import GOOD_ADD, commit_in
from tests.waiting import hold_open

TWO_ITEMS = {"milestones": [{"id": "M1", "name": "Core", "items": [
    {"id": "R-1", "title": "Add", "spec": "1. add works.",
     "tasks": [{"title": "Add", "owns": ["add.py"], "description": "a", "role": "backend-dev"}]},
    {"id": "R-2", "title": "Sub", "spec": "1. sub works.",
     "tasks": [{"title": "Sub", "owns": ["sub.py"], "description": "b", "role": "backend-dev"}]}]}]}
ONE_ITEM = {"milestones": [{"id": "M1", "name": "Core", "items": [
    {"id": "R-1", "title": "Add", "spec": "1. add works.",
     "tasks": [{"title": "Add", "owns": ["add.py"], "description": "a", "role": "backend-dev"}]}]}]}

BLOCKING = [{"severity": "blocking", "file": "add.py", "line": 1, "text": "fix it"}]


@pytest.fixture
def flow(build_api):
    client, f = build_api()
    with client:
        yield f


def drain(f):
    """One drain of the queue, as a run end would do it."""
    flow = f.c.app.state.flow
    f.c.portal.call(flow.drain_start_queue)


def write(f, query, *args):
    with f.c.app.state.flow.conn() as c:
        c.execute(query, args)
        c.commit()


def stop_live_runs(f):
    for r in f.sql("SELECT id FROM run WHERE status = 'running'"):  # the planner's run lingers in the fixture
        resp = f.post(f"/runs/{r['id']}/stop")
        assert resp.status_code == 202 or resp.json()["error"]["code"] == "RUN_NOT_ACTIVE", resp.text  # it may end itself
    f.until(lambda: not f.sql("SELECT 1 FROM run WHERE status = 'running'"), "no run is live")


def rows(f):
    return f.sql("SELECT task_id, kind, role, failures FROM start_queue ORDER BY queued_at, task_id")


def numbered_builder(calls):
    async def backend(client, text, tools):
        if text.startswith("Task"):
            calls.append(text)
            commit_in(client.options.cwd, {"add.py": GOOD_ADD + f"# round {len(calls)}\n"})
            await tools.done("implemented", [])
    return backend


def ready_and_dispatched(f, plan):
    ids = f.plan_and_approve_specs(plan)
    f.until(lambda: all(f.task(t)["status"] == "ready" for t in ids), "ready")
    return ids


def test_the_builder_restarts_after_review_changes_even_though_the_reviewer_run_is_live(flow):
    """The reviewer reports `changes` from inside its own run: the builder start is refused as task busy, then made
    when that run ends. Before the queue it was only audited and the task stayed in building."""
    f, calls, reviews, release = flow, [], [], threading.Event()

    async def reviewer(client, text, tools):
        reviews.append(text)
        if len(reviews) == 1:
            await tools.review_report("changes", "fix it", BLOCKING)
            await hold_open(release)  # the run is still live while the flow sends the task back
        else:
            await tools.review_report("approve", "ok", [])

    f.script.on["backend-dev"] = numbered_builder(calls)
    f.script.on["reviewer"] = reviewer
    tid = ready_and_dispatched(f, ONE_ITEM)[0]
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: [r["kind"] for r in rows(f)] == ["builder_restart"], "the restart is queued, not lost")
    assert rows(f)[0]["failures"] == 0  # a busy refusal is not a failure, not even at the moment it is queued
    assert len(calls) == 1
    release.set()
    f.until(lambda: len(calls) == 2, "the builder was started again")
    f.until(lambda: len(f.get(f"/tasks/{tid}/checks").json()["reviews"]) == 2, "second review")
    assert f.task(tid)["status"] == "review"
    assert rows(f) == []


def test_a_review_refused_as_agent_busy_starts_when_the_reviewer_run_ends(flow):
    """One reviewer, two finished builders: the second review waits and starts as the first run ends."""
    f, calls, reviews, release = flow, [], [], threading.Event()

    async def reviewer(client, text, tools):
        reviews.append(text)
        if len(reviews) == 1:
            await hold_open(release)
        await tools.review_report("approve", "ok", [])

    f.script.on["backend-dev"] = numbered_builder(calls)
    f.script.on["reviewer"] = reviewer
    t1, t2 = ready_and_dispatched(f, TWO_ITEMS)
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: len(reviews) == 1, "first review live")
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: [r["kind"] for r in rows(f)] == ["review"], "second review queued")
    assert rows(f)[0]["task_id"] == t2 and len(reviews) == 1
    assert rows(f)[0]["failures"] == 0
    release.set()
    f.until(lambda: len(reviews) == 2, "second review started", wait_s=3)  # no 5 s poll
    f.until(lambda: rows(f) == [], "queue empty")


def test_a_review_with_no_reviewer_starts_when_a_reviewer_is_added(flow):
    f, calls, reviews = flow, [], []

    async def reviewer(client, text, tools):
        reviews.append(text)
        await tools.review_report("approve", "ok", [])

    write(f, "UPDATE agent SET def_status = 'retired' WHERE role_id = 'reviewer'")
    f.script.on["backend-dev"] = numbered_builder(calls)
    f.script.on["reviewer"] = reviewer
    tid = ready_and_dispatched(f, ONE_ITEM)[0]
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: [r["kind"] for r in rows(f)] == ["review"], "review queued for no agent")
    assert not reviews
    f.ok(f.post("/agents", {"role": "reviewer", "stage_name": "Late reviewer"}), 201)
    f.until(lambda: reviews, "review started by the new agent", wait_s=3)
    f.until(lambda: rows(f) == [], "queue empty")
    assert f.task(tid)["status"] == "review"


def test_a_review_with_no_reviewer_starts_when_the_project_sync_activates_one(flow):
    """The project sync can activate an agent (the definition files say active again): it kicks the queue."""
    f, reviews = flow, []

    async def reviewer(client, text, tools):
        reviews.append(text)
        await tools.review_report("approve", "ok", [])

    write(f, "UPDATE agent SET def_status = 'retired' WHERE role_id = 'reviewer'")
    f.script.on["backend-dev"] = numbered_builder([])
    f.script.on["reviewer"] = reviewer
    tid = ready_and_dispatched(f, ONE_ITEM)[0]
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: [r["kind"] for r in rows(f)] == ["review"], "review queued for no agent")
    assert not reviews
    f.ok(f.post("/sync"))  # the files still say the reviewer is active
    f.until(lambda: reviews, "review started by the sync", wait_s=3)
    f.until(lambda: rows(f) == [], "queue empty")
    assert f.task(tid)["status"] == "review"


def test_a_queued_start_is_made_right_away_when_nothing_is_live(flow):
    """No run is live, so no run will end: the start is tried straight after it is queued. Here it is obsolete (the
    task is not in review), so it is dropped with an audit row instead of waiting for ever."""
    f = flow
    tid = ready_and_dispatched(f, ONE_ITEM)[0]
    flow_svc = f.c.app.state.flow
    stop_live_runs(f)
    f.c.portal.call(flow_svc.queue_start, "demo", tid, "review", "reviewer", {})
    f.until(lambda: rows(f) == [], "queue empty")
    assert "dropped queued start" in [a["action"] for a in f.get("/audit").json()["items"]]


def test_the_same_start_is_queued_once(flow):
    f = flow
    tid = ready_and_dispatched(f, ONE_ITEM)[0]
    with f.c.app.state.flow.conn() as c:
        from moshpit.flow import start_queue
        for text in ("first", "second"):
            start_queue.enqueue(c, "demo", tid, "builder_restart", "backend-dev", {"prompt": text})
        start_queue.enqueue(c, "demo", tid, "review", "reviewer", {})
        c.commit()
    assert sorted(r["kind"] for r in rows(f)) == ["builder_restart", "review"]
    assert f.sql("SELECT payload FROM start_queue WHERE kind = 'builder_restart'")[0]["payload"] == '{"prompt": "second"}'


def test_a_start_that_fails_for_another_reason_three_times_marks_the_task_stuck(flow):
    """A builder start for an agent of the wrong role is refused, not busy: it counts, and the third strike stops it."""
    f, calls = flow, []
    f.script.on["backend-dev"] = numbered_builder(calls)
    tid = ready_and_dispatched(f, ONE_ITEM)[0]
    reviewer = f.sql("SELECT id FROM agent WHERE role_id = 'reviewer' AND def_status = 'active'")[0]["id"]
    write(f, "UPDATE task SET status = 'building' WHERE id = ?", tid)
    with f.c.app.state.flow.conn() as c:
        from moshpit.flow import start_queue
        start_queue.enqueue(c, "demo", tid, "builder_restart", "backend-dev", {"prompt": "again", "agent_id": reviewer})
        c.commit()
    for strike in (1, 2):
        drain(f)
        assert [r["failures"] for r in rows(f)] == [strike] and f.task(tid)["status"] == "building"
    drain(f)
    assert rows(f) == []
    t = f.task(tid)
    assert t["status"] == "stuck"
    rows_ = f.sql("SELECT detail FROM audit_event WHERE object_id = ? AND action = 'builder restart failed'", tid)
    assert len(rows_) == 1 and "ROLE_MISMATCH" in rows_[0]["detail"]  # the code is kept, apart from the text


def test_a_busy_refusal_is_not_a_failure(flow):
    f = flow
    flow_svc = f.c.app.state.flow
    tid = ready_and_dispatched(f, ONE_ITEM)[0]
    release = threading.Event()

    async def hold(client, text, tools):
        await hold_open(release)

    f.script.on["backend-dev"] = hold
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: f.task(tid)["status"] == "building" and f.sql("SELECT 1 FROM run WHERE status = 'running'"), "live")
    agent = f.task(tid)["agent_id"]
    with flow_svc.conn() as c:
        from moshpit.flow import start_queue
        start_queue.enqueue(c, "demo", tid, "builder_restart", "backend-dev", {"prompt": "again", "agent_id": agent})
        c.commit()
    for _ in range(5):
        drain(f)
    assert [(r["kind"], r["failures"]) for r in rows(f)] == [("builder_restart", 0)]
    release.set()


def test_the_queue_survives_a_restart(flow):
    from moshpit.flow import start_queue
    f = flow
    tid = ready_and_dispatched(f, ONE_ITEM)[0]
    with f.c.app.state.flow.conn() as c:
        start_queue.enqueue(c, "demo", tid, "review", "reviewer", {})
        c.commit()
    from moshpit.flow.service import FlowService
    old = f.c.app.state.flow
    fresh = FlowService(old.db_path, old.bus, old.get_mgr, "local")
    with fresh.conn() as c:
        assert [(r["task_id"], r["kind"]) for r in start_queue.pending(c)] == [(tid, "review")]


def test_a_queue_left_by_a_stopped_server_is_drained_at_start(build_api):
    import sqlite3
    client, f = build_api()
    db_path = client.app.state.db_path
    with sqlite3.connect(db_path) as c:
        c.execute("INSERT INTO start_queue (project_id, task_id, kind, role, payload, failures, queued_at)"
                  " VALUES ('demo', 'T-404', 'review', 'reviewer', '{}', 0, '2026-01-01T00:00:00Z')")
    with client:
        f.until(lambda: f.sql("SELECT 1 FROM start_queue") == [], "queue drained at server start")
        assert "dropped queued start" in [a["action"] for a in f.get("/audit").json()["items"]]


def test_a_drain_that_starts_something_asks_the_dispatcher_for_a_pass(build_api):
    """With auto dispatch on, a ready task that a pause kept back is started by the pass the drain asks for after it
    started a queued start. The pause is taken off in the database, which sends no event: only the wake can cause the
    pass. A drain that starts nothing asks for none."""
    client, f = build_api(acceptance=True, dispatch_auto=True)
    with client:
        async def idle(client, text, tools):
            return None

        f.script.on["backend-dev"] = idle
        f.script.on["po-agent"] = idle
        f.ok(f.post("/build/dispatcher/pause", json={"reason": "test"}))
        write(f, "INSERT INTO task (project_id, id, uid, phase_id, title, status, role_id, branch, created_by, created_at, owns)"
                 " VALUES ('demo', 'T-91', 'u91', 'build', 'Waits', 'ready', 'backend-dev', 'moshpit/t-91', 'test',"
                 " '2026-01-01T00:00:00Z', '[]')")
        write(f, "DELETE FROM dispatch_state")  # no event: nothing asks for a pass
        with f.c.app.state.flow.conn() as c:
            from moshpit.flow import acceptance, start_queue
            acceptance.claim(c, "demo", "R-9")
            start_queue.enqueue(c, "demo", "T-404", "review", "reviewer", {})  # dropped: starts nothing
            c.commit()
        drain(f)
        assert rows(f) == [] and f.task("T-91")["status"] == "ready"
        with f.c.app.state.flow.conn() as c:
            start_queue.enqueue(c, "demo", start_queue.item_key("R-9"), "scenarios", "po-agent", {"item": "R-9", "note": ""})
            c.commit()
        drain(f)  # the scenario writer starts: a freed or used agent may change what the dispatcher can do
        f.until(lambda: f.task("T-91")["status"] in ("building", "review"), "started by the pass the drain asked for")


def test_two_drains_at_once_count_a_failure_once(flow):
    """A run end and an enqueue can ask for a drain together. The second waits for the first and does not count the
    failure the first just counted."""
    import asyncio

    from moshpit.flow import start_queue
    from moshpit.gates.errors import GateError
    f = flow
    tid = ready_and_dispatched(f, ONE_ITEM)[0]
    svc = f.c.app.state.flow

    async def refuses_slowly(pid, task_id):  # a start that takes a moment, then fails for a reason that is not busy
        await asyncio.sleep(0)
        raise GateError(409, "BROKEN", "the start is broken")

    svc.start_review = refuses_slowly
    with svc.conn() as c:
        start_queue.enqueue(c, "demo", tid, "review", "reviewer", {})
        c.commit()

    async def both():
        await asyncio.gather(svc.drain_start_queue(), svc.drain_start_queue())

    f.c.portal.call(both)
    assert [r["failures"] for r in rows(f)] == [1]
    drain(f)  # a drain of its own, later: a real second chance
    assert [r["failures"] for r in rows(f)] == [2]


def test_a_row_queued_again_during_a_start_is_not_deleted_by_the_old_start(conn):
    """The drain deletes the row it started only when nobody changed it meanwhile."""
    from moshpit.flow import start_queue
    conn.execute("PRAGMA foreign_keys = OFF")  # no project row is needed to test the queue table
    start_queue.enqueue(conn, "demo", "T-1", "builder_restart", "backend-dev", {"prompt": "old"})
    seen = start_queue.pending(conn)[0]
    start_queue.enqueue(conn, "demo", "T-1", "builder_restart", "backend-dev", {"prompt": "new"})  # queued again meanwhile
    start_queue.remove(conn, seen)
    assert [r["payload"] for r in start_queue.pending(conn)] == [{"prompt": "new"}]
    start_queue.remove(conn, start_queue.pending(conn)[0])
    assert start_queue.pending(conn) == []


# a row that is busy for ever does not hold back the rows behind it
LATER = ["review", "builder_restart", "scenarios"]


@pytest.mark.parametrize("busy_kind", ["builder_restart", "review"])
@pytest.mark.parametrize("later_kind", LATER)
def test_a_row_that_stays_busy_does_not_block_a_later_row(flow, busy_kind, later_kind):
    from moshpit.flow import start_queue
    f = flow
    tid, other = "T-70", "T-71"
    stop_live_runs(f)
    for t in (tid, other):
        write(f, "INSERT INTO task (project_id, id, uid, phase_id, title, status, role_id, branch, created_by, created_at, owns)"
                 " VALUES ('demo', ?, ?, 'build', 'x', 'ready', 'backend-dev', 'moshpit/x', 'test', '2026-01-01T00:00:00Z', '[]')",
              t, "u" + t)
    if busy_kind == "review":  # no reviewer agent is a busy refusal: the review waits for one
        write(f, "UPDATE task SET status = 'review' WHERE id = ?", tid)
        write(f, "UPDATE agent SET def_status = 'retired' WHERE role_id = 'reviewer'")
        busy_row = (tid, "review", "reviewer", {})
    else:  # a live run on the task is busy
        release = threading.Event()

        async def hold(client, text, tools):
            await hold_open(release)

        f.script.on["backend-dev"] = hold
        f.ok(f.post(f"/tasks/{tid}/assign"), 201)
        f.until(lambda: f.task(tid)["status"] == "building", "live")
        busy_row = (tid, "builder_restart", "backend-dev", {"prompt": "again", "agent_id": f.task(tid)["agent_id"]})
    later_key = start_queue.item_key("R-9") if later_kind == "scenarios" else other  # none of them is wanted any more
    later_row = (later_key, later_kind, "x", {"item": "R-9", "note": ""})
    with f.c.app.state.flow.conn() as c:
        start_queue.enqueue(c, "demo", *busy_row[:3], busy_row[3])
        start_queue.enqueue(c, "demo", later_row[0], later_row[1], later_row[2], later_row[3])
        c.commit()
    drain(f)
    left = [(r["task_id"], r["kind"], r["failures"]) for r in rows(f)]
    assert left == [(tid, busy_kind, 0)], left  # the later row was answered (dropped), the busy one waits, uncounted
    if busy_kind == "builder_restart":
        release.set()
