"""A task in building or review that nothing works on is stalled: shown at once on Home, restarted once through the
start queue, stuck the second time. A draft spec that blocks tasks raises a card. One stalled pass runs at server start
and when the last live run ends; there is no timer."""

import threading

import pytest

from moshpit import audit, stops
from moshpit.flow import autopilot, plan, stall
from tests.flow_env import GOOD_ADD, commit_in
from tests.test_approvals import set_rules
from tests.waiting import hold_open, until

ONE_ITEM = {"milestones": [{"id": "M1", "name": "Core", "items": [
    {"id": "R-1", "title": "Add", "spec": "1. add works.",
     "tasks": [{"title": "Add", "owns": ["add.py"], "description": "a", "role": "backend-dev"}]}]}]}
TWO_ITEMS = {"milestones": [{"id": "M1", "name": "Core", "items": [
    {"id": "R-1", "title": "Add", "spec": "1. add works.",
     "tasks": [{"title": "Add", "owns": ["add.py"], "description": "a", "role": "backend-dev"}]},
    {"id": "R-2", "title": "Sub", "spec": "1. sub works.", "after": ["R-1"],
     "tasks": [{"title": "Sub", "owns": ["sub.py"], "description": "b", "role": "backend-dev", "covers": "1"},
               {"title": "Mul", "owns": ["mul.py"], "description": "c", "role": "backend-dev"}]}]}]}


@pytest.fixture
def flow(build_api):
    client, f = build_api()
    with client:
        yield f


def write(f, query, *args):
    with f.c.app.state.flow.conn() as c:
        c.execute(query, args)
        c.commit()


NOT_LEAD = ("SELECT r.id FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
            " JOIN project p ON p.id = r.project_id WHERE r.status = 'running' AND a.role_id != p.lead_role")


def stop_live_runs(f):
    """Stop every run that will end. The lead's run (a notice starts it) lives for ever and is left alone."""
    for r in f.sql(NOT_LEAD):
        f.ok(f.post(f"/runs/{r['id']}/stop"))
    f.until(lambda: not f.sql(NOT_LEAD), "no run is live")


def ready_task(f, plan=ONE_ITEM):
    ids = f.plan_and_approve_specs(plan)
    f.until(lambda: all(f.task(t)["status"] == "ready" for t in ids), "ready")
    return ids


def stalled_ids(f):
    return [s["id"] for s in f.get("/next").json()["stalled"]]


def pass_now(f):
    flow = f.c.app.state.flow
    f.c.portal.call(flow.stalled_pass)


# 1. the invariant ------------------------------------------------------------------------------

# (status, a review of this round exists, a start is queued, a gate is open, expected: stalled)
INVARIANT = [
    ("building", False, False, False, True),
    ("building", False, True, False, False),   # a start is queued for it
    ("building", False, False, True, False),   # a gate waits for a person
    ("review", False, False, False, True),     # no review is running or reported
    ("review", True, False, False, False),     # reported: the merge steps own it from here (time rule only)
    ("review", False, True, False, False),
    ("ready", False, False, False, False),
    ("done", False, False, False, False),
    ("cancelled", False, False, False, False),
]


@pytest.mark.parametrize("status,reviewed,queued,gated,expected", INVARIANT)
def test_the_invariant_table(flow, status, reviewed, queued, gated, expected):
    f = flow
    tid = ready_task(f)[0]
    stop_live_runs(f)
    write(f, "UPDATE task SET status = ? WHERE project_id = 'demo' AND id = ?", status, tid)
    if reviewed:
        write(f, "INSERT INTO review (project_id, uid, task_id, run_id, verdict, summary, findings, created_at)"
                 " VALUES ('demo', 'u1', ?, NULL, 'approve', 's', '[]', '2999-01-01T00:00:00Z')", tid)
    if queued:
        write(f, "INSERT INTO start_queue (project_id, task_id, kind, role, payload, failures, queued_at)"
                 " VALUES ('demo', ?, 'review', 'reviewer', '{}', 0, '2026-01-01T00:00:00Z')", tid)
    if gated:
        write(f, "INSERT INTO approval (project_id, id, uid, gate, title, task_id, status, configured_mode, mode, payload,"
                 " created_at) VALUES ('demo', 'AP-X', 'ux', 'merge', 't', ?, 'open', 'human', 'human', '{}',"
                 " '2026-01-01T00:00:00Z')", tid)
    assert (tid in stalled_ids(f)) is expected


def test_a_task_with_a_live_run_is_not_stalled(flow):
    f, release = flow, threading.Event()

    async def hold(client, text, tools):
        await hold_open(release)

    f.script.on["backend-dev"] = hold
    tid = ready_task(f)[0]
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: (t := f.task(tid))["status"] == "building" and f.sql("SELECT 1 FROM run WHERE agent_id = ? AND status = 'running'",
                                                                         t["agent_id"]), "builder live")
    assert tid not in stalled_ids(f)
    release.set()


# 2. restart once, then stuck -------------------------------------------------------------------

def test_a_stalled_builder_is_restarted_once_and_then_marked_stuck(flow):
    f, release, starts = flow, threading.Event(), []

    async def hold(client, text, tools):
        starts.append(text)
        await hold_open(release)
        raise RuntimeError("the builder died")  # its end is the last run end; a person's stop would set the task aside

    f.script.on["backend-dev"] = hold
    tid = ready_task(f)[0]
    stop_live_runs(f)
    write(f, "UPDATE task SET status = 'building' WHERE project_id = 'demo' AND id = ?", tid)
    pass_now(f)
    f.until(lambda: len(starts) == 1, "restarted once")
    assert "restarted stalled task" in [a["action"] for a in f.get("/audit").json()["items"]]
    release.set()
    t = f.wait_task(tid, "stuck")  # the pass that comes with it finds the task stalled again
    assert len(starts) == 1  # not restarted a second time
    notes = [r["detail"] for r in f.sql("SELECT detail FROM audit_event WHERE object_id = ? AND action = 'changed task status'", tid)]
    assert any("stalled again" in n for n in notes)
    assert f.get("/next").json()["action"]["kind"] == "stuck"
    assert t["status"] == "stuck"
    f.until(lambda: any(role == "lead" and tid in text and "stalled again after one restart" in text
                        for role, text in f.script.calls), "the lead was told")


def stall_twice(f, monkeypatch, kind):
    """A stalled task of `kind` (building or review) whose restart starts nothing (the start is taken and dropped),
    so the next pass finds it stalled again and marks it stuck. Returns the id."""
    tid = ready_task(f)[0]
    stop_live_runs(f)
    monkeypatch.setattr(f.c.app.state.flow, "queue_start", lambda *a, **k: None)
    write(f, "UPDATE task SET status = ? WHERE project_id = 'demo' AND id = ?", kind, tid)
    pass_now(f)  # the first stall: restarted
    assert f.sql("SELECT 1 FROM audit_event WHERE object_id = ? AND action = 'restarted stalled task'", tid)
    pass_now(f)  # the second: stuck
    return tid


@pytest.mark.parametrize("kind,action,retryable", [("building", "builder restart failed", False),
                                                  ("review", "review step failed", True)])
def test_stalled_again_goes_through_the_one_failed_step_helper(flow, monkeypatch, kind, action, retryable):
    """The lead is told, the audit row carries its own code, the stuck task is published, and the stuck marking says
    whether the retry-review button applies: a stalled review is a review step that stopped, a stalled builder is not."""
    from moshpit.flow import retry, service
    f, published = flow, []
    real = service.tasks.publish_task
    monkeypatch.setattr(service.tasks, "publish_task", lambda bus, pid, t: (published.append((t["id"], t["status"])),
                                                                          real(bus, pid, t)))
    tid = stall_twice(f, monkeypatch, kind)
    assert f.task(tid)["status"] == "stuck"
    assert (tid, "stuck") in published
    f.until(lambda: any(role == "lead" and tid in text and "stalled again after one restart" in text
                        for role, text in f.script.calls), "the lead was told")
    row = f.sql("SELECT detail FROM audit_event WHERE object_id = ? AND action = ?", tid, action)
    assert row and "STALLED_AGAIN" in row[0]["detail"]
    with f.c.app.state.flow.conn() as c:
        assert retry.review_step_stuck(c, "demo", tid) is retryable


def test_a_stalled_review_is_started_through_the_queue(build_api):
    """A task in review that no review run belongs to (the server died after the build, before the review started):
    the pass at the end of the last live run finds it and starts the review through the queue. A reviewer run that
    ends without a report is not this case: that already marks the task stuck."""
    client, f = build_api()
    reviews = []

    async def reviewer(client, text, tools):
        reviews.append(text)  # the run lingers: its turn ends without a report

    async def backend(client, text, tools):
        commit_in(client.options.cwd, {"add.py": GOOD_ADD})
        await tools.done("implemented", [])

    async def process_died(pid, tid, run_id):
        return None  # the step that checks the build and starts the review never ran

    with client:
        f.c.app.state.flow._after_build = process_died
        f.script.on["reviewer"] = reviewer
        f.script.on["backend-dev"] = backend
        tid = ready_task(f)[0]
        f.ok(f.post("/build/dispatch"))
        f.until(lambda: f.task(tid)["status"] == "review", "in review, with no review started")
        assert not reviews
        # the builder's and the planner's runs end: the last end is the event of the stalled pass
        for r in f.sql("SELECT id FROM run WHERE status = 'running'"):
            resp = f.post(f"/runs/{r['id']}/stop")
            assert resp.status_code == 202 or resp.json()["error"]["code"] == "RUN_NOT_ACTIVE", resp.text
        until(lambda: len(reviews) == 1, "the review was started by the pass",
              observe=lambda: (f.task(tid)["status"], f.sql("SELECT kind, failures, last_error FROM start_queue")))
        assert f.task(tid)["status"] == "review"
        assert f.sql("SELECT COUNT(*) AS n FROM audit_event WHERE action = 'restarted stalled task' AND object_id = ?",
                     tid)[0]["n"] == 1


def restarts(f, tid):
    return f.sql("SELECT COUNT(*) AS n FROM audit_event WHERE action = 'restarted stalled task' AND object_id = ?", tid)[0]["n"]


def test_an_old_restart_does_not_count_after_the_task_moved_on(flow, monkeypatch):
    """The restart counter counts the restarts since the task last moved into its current status. A task that was
    restarted, went on to review and was sent back to building is in a new building phase: its next stall is a
    first stall, restarted, not stuck."""
    from moshpit.gates import tasks
    f, queued = flow, []
    svc = f.c.app.state.flow
    tid = ready_task(f)[0]
    stop_live_runs(f)
    monkeypatch.setattr(svc, "queue_start", lambda *a, **k: queued.append(a))
    write(f, "UPDATE task SET status = 'building' WHERE project_id = 'demo' AND id = ?", tid)
    pass_now(f)
    assert restarts(f, tid) == 1 and len(queued) == 1
    with svc.conn() as c:  # the builder finished, the review sent it back: a new building phase
        tasks.apply_transition(c, "demo", tid, "review", actor_type="moshpit", actor_id="t")
        tasks.apply_transition(c, "demo", tid, "building", actor_type="moshpit", actor_id="t")
        c.commit()
    pass_now(f)
    assert f.task(tid)["status"] == "building"  # not stuck
    assert restarts(f, tid) == 2 and len(queued) == 2
    pass_now(f)  # a stall in the same phase is the second one
    assert f.task(tid)["status"] == "stuck"


@pytest.mark.parametrize("first,second", [("review", "building"), ("building", "review")])
def test_a_restart_counts_only_in_the_phase_it_was_made_in(flow, monkeypatch, first, second):
    """A restart made in one status is not counted in the other: the counter looks for the move into the status the
    task is in now, whichever it is. Restarted in `first`, moved on to `second`, stalled there: restarted, not stuck."""
    from moshpit.gates import tasks
    f, queued = flow, []
    svc = f.c.app.state.flow
    tid = ready_task(f)[0]
    stop_live_runs(f)
    monkeypatch.setattr(svc, "queue_start", lambda *a, **k: queued.append(a))

    def move(*statuses):
        with svc.conn() as c:
            for s in statuses:
                tasks.apply_transition(c, "demo", tid, s, actor_type="moshpit", actor_id="t")
            c.commit()

    move(*(("building", "review") if first == "review" else ("building",)))
    pass_now(f)
    assert restarts(f, tid) == 1 and f.task(tid)["status"] == first
    move(second)
    pass_now(f)
    assert f.task(tid)["status"] == second  # not stuck
    assert restarts(f, tid) == 2 and len(queued) == 2


def test_a_failed_queue_start_leaves_no_restart_row_and_the_next_pass_restarts(flow, monkeypatch):
    f, queued = flow, []
    svc = f.c.app.state.flow
    tid = ready_task(f)[0]
    stop_live_runs(f)
    write(f, "UPDATE task SET status = 'building' WHERE project_id = 'demo' AND id = ?", tid)

    def boom(*a, **k):
        raise RuntimeError("queue write failed")

    monkeypatch.setattr(svc, "queue_start", boom)
    pass_now(f)
    assert restarts(f, tid) == 0 and f.task(tid)["status"] == "building"  # nothing recorded, not counted as a restart
    monkeypatch.setattr(svc, "queue_start", lambda *a, **k: queued.append(a))
    pass_now(f)
    assert restarts(f, tid) == 1 and len(queued) == 1


# What the invariant counts as "something works on it" besides a run, a queued start and a gate ------------------

def test_a_flow_step_in_flight_covers_the_task(flow):
    f = flow
    svc = f.c.app.state.flow
    tid = ready_task(f)[0]
    stop_live_runs(f)
    write(f, "UPDATE task SET status = 'building' WHERE project_id = 'demo' AND id = ?", tid)
    assert tid in stalled_ids(f)
    svc.inflight[("demo", tid)] = 1
    try:
        assert tid not in stalled_ids(f)
    finally:
        svc.inflight.pop(("demo", tid))


def test_tests_running_cover_the_task(flow):
    f = flow
    svc = f.c.app.state.flow
    tid = ready_task(f)[0]
    stop_live_runs(f)
    write(f, "UPDATE task SET status = 'building' WHERE project_id = 'demo' AND id = ?", tid)
    svc.checking[("demo", tid)] = "tests"
    try:
        assert tid not in stalled_ids(f)
    finally:
        svc.checking.pop(("demo", tid))


def test_a_task_in_review_is_not_stalled_when_the_project_reviews_by_hand(build_api):
    client, f = build_api(auto_review=False)
    with client:
        tid = ready_task(f)[0]
        stop_live_runs(f)
        write(f, "UPDATE task SET status = 'review' WHERE project_id = 'demo' AND id = ?", tid)
        assert tid not in stalled_ids(f)
        pass_now(f)
        assert restarts(f, tid) == 0 and f.task(tid)["status"] == "review"


@pytest.mark.parametrize("step", ["_send_back_step", "_after_build_step"])
def test_the_flow_steps_that_move_a_task_on_count_as_in_flight(flow, monkeypatch, step):
    """_send_back and _after_build wrap their step in `_working`: while the step runs, the task is covered."""
    f, seen = flow, []
    svc = f.c.app.state.flow
    tid = ready_task(f)[0]

    async def probe(*a, **k):
        seen.append(svc.inflight.get(("demo", tid)))

    monkeypatch.setattr(svc, step, probe)
    entry = svc._send_back if step == "_send_back_step" else svc._after_build
    args = ("demo", tid, "text") if step == "_send_back_step" else ("demo", tid, "run-1")
    f.c.portal.call(entry, *args)
    assert seen == [1] and ("demo", tid) not in svc.inflight  # counted during the step, gone after it


# 3. when the pass runs -------------------------------------------------------------------------

def test_one_pass_runs_when_the_last_live_run_ends(flow):
    f = flow
    svc = f.c.app.state.flow
    f.ok(f.post("/advisor", {}), 201)  # a run that stays until it is stopped, so the planner's end is not the last
    ready_task(f)
    before = svc.stall_passes
    assert f.sql("SELECT 1 FROM run WHERE status = 'running'")
    stop_live_runs(f)
    f.until(lambda: svc.stall_passes == before + 1, "one pass after the last run ended")
    f.c.portal.call(svc.drain_start_queue)  # an event round trip; nothing else must have run a pass
    assert svc.stall_passes == before + 1


def test_no_pass_while_another_run_is_live(flow):
    f, release = flow, threading.Event()

    async def hold(client, text, tools):
        await hold_open(release)

    f.script.on["backend-dev"] = hold
    tid = ready_task(f)[0]
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: f.sql("SELECT 1 FROM run WHERE agent_id = ? AND status = 'running'", f.task(tid)["agent_id"]),
            "builder live")
    svc = f.c.app.state.flow
    before = svc.stall_passes
    planner = "SELECT id FROM run WHERE status = 'running' AND agent_id IN (SELECT id FROM agent WHERE role_id = 'planner')"
    for r in f.sql(planner):
        f.ok(f.post(f"/runs/{r['id']}/stop"))
    f.until(lambda: not f.sql(planner), "planner run ended")
    f.c.portal.call(svc.drain_start_queue)
    assert svc.stall_passes == before  # the builder run is still live
    release.set()


def test_a_pass_runs_at_server_start_and_restarts_what_a_stopped_server_left(build_api):
    import sqlite3
    client, f = build_api()
    starts = []

    async def builder_script(c, text, tools):
        starts.append(text)

    f.script.on["backend-dev"] = builder_script
    # the database a stopped server left: a task in building and no run
    with sqlite3.connect(client.app.state.db_path) as c:
        c.execute("INSERT INTO task (project_id, id, uid, phase_id, title, status, role_id, branch, created_by, created_at, owns)"
                  " VALUES ('demo', 'T-90', 'u90', 'build', 'Left behind', 'building', 'backend-dev', 'moshpit/t-90', 'test',"
                  " '2026-01-01T00:00:00Z', '[]')")
    with client:
        f.until(lambda: starts, "restarted at server start")
        assert client.app.state.flow.stall_passes >= 1


# 4. the draft-spec card ----------------------------------------------------------------------------

def draft_card(f):
    a = f.get("/next").json()["action"]
    return a if a["kind"] == "draft_spec" else None


def test_a_draft_spec_that_blocks_tasks_raises_a_card_with_the_count(flow):
    f = flow
    ready_task(f, TWO_ITEMS)
    stop_live_runs(f)
    write(f, "UPDATE spec SET status = 'draft' WHERE project_id = 'demo' AND item_id = 'R-1'")
    write(f, "UPDATE approval SET status = 'withdrawn' WHERE project_id = 'demo' AND gate = 'spec'")
    write(f, "UPDATE task SET status = 'spec' WHERE project_id = 'demo'")
    card = draft_card(f)
    assert card and "R-1" in card["title"] and card["count"] == 3  # its own task and the two that wait for it
    assert card["screen"] == "spec-review" and card["item"] == "R-1" and card["do"] == "spec_gate"


def test_asking_for_a_draft_spec_puts_it_on_spec_review_and_approving_frees_the_tasks(flow):
    f = flow
    ready_task(f, TWO_ITEMS)
    stop_live_runs(f)
    write(f, "UPDATE spec SET status = 'draft' WHERE project_id = 'demo' AND item_id = 'R-1'")
    write(f, "UPDATE approval SET status = 'withdrawn' WHERE project_id = 'demo' AND gate = 'spec'")
    write(f, "UPDATE task SET status = 'spec' WHERE project_id = 'demo' AND item_id = 'R-1'")
    f.ok(f.post("/specs/R-1/ask"), 201)
    [item] = f.get("/spec-review").json()["items"]
    assert item["item_id"] == "R-1" and draft_card(f) is None
    again = f.ok(f.post("/specs/R-1/ask"), 201)  # asked for already: the same approval, not a second one
    assert again["approval_id"] == item["approval_id"] and len(f.get("/spec-review").json()["items"]) == 1
    f.ok(f.decide(item["approval_id"], "approve"))
    assert f.task(f.sql("SELECT id FROM task WHERE item_id = 'R-1'")[0]["id"])["status"] != "spec"


@pytest.mark.parametrize("item,status", [("R-9", 404), ("R-1", 409)], ids=["no-such-spec", "approved"])
def test_only_a_draft_spec_can_be_asked_for(flow, item, status):
    ready_task(flow, TWO_ITEMS)
    assert flow.post(f"/specs/{item}/ask").status_code == status


def draft_with_no_gate(f):
    ready_task(f, TWO_ITEMS)
    stop_live_runs(f)
    write(f, "UPDATE spec SET status = 'draft' WHERE project_id = 'demo' AND item_id = 'R-1'")
    write(f, "UPDATE approval SET status = 'withdrawn' WHERE project_id = 'demo' AND gate = 'spec'")
    write(f, "UPDATE task SET status = 'spec' WHERE project_id = 'demo' AND item_id = 'R-1'")


OPEN_SPEC = "SELECT id FROM approval WHERE project_id = 'demo' AND gate = 'spec' AND status = 'open'"


def test_two_requests_at_once_make_one_approval(flow):
    f = flow
    draft_with_no_gate(f)
    app = f.c.app.state.flow
    for _ in range(8):  # without one transaction for the check and the insert, nearly every round makes two
        start, got = threading.Barrier(2), []

        def ask():
            with app.conn() as c:
                start.wait()
                got.append(plan.ask_for_draft(c, app.bus, "demo", "R-1", "po")["approval_id"])

        both = [threading.Thread(target=ask) for _ in range(2)]
        for t in both:
            t.start()
        for t in both:
            t.join()
        assert len(f.sql(OPEN_SPEC)) == 1 and len(got) == 2 and got[0] == got[1], got
        write(f, "UPDATE approval SET status = 'withdrawn' WHERE project_id = 'demo' AND gate = 'spec'")


def test_a_rejected_spec_is_not_asked_for_again_while_the_planner_has_it(flow):
    f = flow
    draft_with_no_gate(f)
    release = threading.Event()

    async def planner(client, text, tools):
        await hold_open(release)

    f.script.on["planner"] = planner
    first = f.ok(f.post("/specs/R-1/ask"), 201)
    f.ok(f.decide(first["approval_id"], "reject", note="say how sums round"))
    f.until(lambda: [role for role, _ in f.script.calls if role == "planner"][1:], "the planner has the note")
    assert draft_card(f) is None
    r = f.post("/specs/R-1/ask")
    assert (r.status_code, r.json()["error"]["code"]) == (409, "SPEC_WITH_PLANNER")
    busy = f.post("/planning/start")  # its turn is in work: nothing is pushed into it
    assert (busy.status_code, busy.json()["error"]["code"]) == (409, "AGENT_BUSY")
    assert f.sql(OPEN_SPEC) == []
    release.set()


def test_a_note_that_waits_for_the_planner_is_told_with_a_button(flow):
    f = flow
    draft_with_no_gate(f)
    with f.c.app.state.flow.conn() as c:
        stops.keep(c, "demo", "planner_note", ["demo", "say how sums round"])
        c.commit()
    act = f.get("/next").json()["action"]
    assert (act["kind"], act["do"]) == ("stuck", "plan") and "note" in act["detail"], act
    assert f.post("/specs/R-1/ask").json()["error"]["code"] == "SPEC_WITH_PLANNER"
    write(f, "UPDATE held_step SET args = ? WHERE step = 'planner_note'", '["demo", "say how sums round", "RUN-1"]')
    assert draft_card(f) is not None  # a run took the note: it does not wait any more


def test_a_planner_that_is_only_queued_has_the_specs_too(flow):
    class Queued:
        live: dict = {}

        def busy_agents(self, pid):
            return {r["id"] for r in flow.sql("SELECT id FROM agent WHERE project_id = 'demo' AND role_id = 'planner'")}

        def pending_runs(self, pid):
            return {"RUN-9"}

    with flow.c.app.state.flow.conn() as c:
        assert stall.planner_has_specs(c, "demo") is None
        assert stall.planner_has_specs(c, "demo", Queued()) == "running"
    write(flow, "UPDATE agent SET status = 'running' WHERE project_id = 'demo' AND role_id = 'planner'")
    with flow.c.app.state.flow.conn() as c:
        assert stall.planner_has_specs(c, "demo") == "running"  # what is stored says it too


def planner_answers_in_words(f):
    async def planner(client, text, tools):
        return

    f.script.on["planner"] = planner


def planner_turns(f):
    return [text for role, text in f.script.calls if role == "planner"]


@pytest.mark.parametrize("how", ["a reject", "a note that was not taken"])
def test_a_planner_whose_turn_ended_without_a_plan_does_not_have_the_spec(flow, how):
    f = flow
    draft_with_no_gate(f)
    planner_answers_in_words(f)
    before = len(planner_turns(f))
    if how == "a reject":
        first = f.ok(f.post("/specs/R-1/ask"), 201)
        f.ok(f.decide(first["approval_id"], "reject", note="say how sums round"))
    else:
        with f.c.app.state.flow.conn() as c:
            stops.keep(c, "demo", "planner_note", ["demo", "say how sums round"])
            c.commit()
        f.ok(f.post("/planning/start"), 201)
    f.until(lambda: len(planner_turns(f)) > before and draft_card(f), "the draft card is back")
    f.ok(f.post("/planning/start"), 201)  # its run is still open: it gets the words
    f.until(lambda: len(planner_turns(f)) > before + 1 and draft_card(f), "the planner got them")
    f.ok(f.post("/specs/R-1/ask"), 201)


@pytest.mark.parametrize("who", ["lead", "human"])
def test_a_planner_that_waits_for_an_answer_has_the_spec_and_takes_no_new_start(flow, who):
    f = flow
    draft_with_no_gate(f)
    with f.c.app.state.flow.conn() as c:
        set_rules(c, "demo", ("question", who, None, None))

    async def planner(client, text, tools):
        await tools.ask_po("How do sums round?", "The spec does not say.", ["up", "down"], "up", True, "what",
                           why="The answer decides how a sum rounds.",
                           option_effects=["up: round up.", "down: round down."])

    f.script.on["planner"] = planner
    first = f.ok(f.post("/specs/R-1/ask"), 201)
    f.ok(f.decide(first["approval_id"], "reject", note="say how sums round"))
    f.until(lambda: f.sql("SELECT 1 FROM agent WHERE project_id = 'demo' AND role_id = 'planner' AND status = 'paused'"),
            "the planner asked and ended its turn")
    turns = len(planner_turns(f))
    assert draft_card(f) is None
    assert f.post("/specs/R-1/ask").json()["error"]["code"] == "SPEC_WITH_PLANNER"
    r = f.post("/planning/start")
    assert (r.status_code, r.json()["error"]["code"]) == (409, "PLANNER_ASKS_PO")  # listed in the PO inbox
    assert "waits for an answer" in r.json()["error"]["message"]
    assert len(planner_turns(f)) == turns and f.sql(OPEN_SPEC) == []


@pytest.mark.parametrize("state,code", [
    ({"paused": True}, "SEAT_PAUSED"),  # as the rate limit pause leaves it
    ({"asks": {"Which?": None}}, "PLANNER_ASKS"),  # a moshpit_ask nobody has answered yet
], ids=["paused", "asks"])
def test_an_open_planner_run_that_can_take_no_message_is_said(flow, state, code):
    f = flow
    draft_with_no_gate(f)
    planner_answers_in_words(f)
    f.ok(f.post("/planning/start"), 201)
    f.until(lambda: planner_turns(f) and draft_card(f), "the planner's turn is over")
    turns = len(planner_turns(f))
    for run in f.c.app.state.runs.live.values():
        if run.role_id == "planner":
            vars(run).update(state)
    r = f.post("/planning/start")
    assert (r.status_code, r.json()["error"]["code"]) == (409, code), r.text
    assert len(planner_turns(f)) == turns


def test_a_persons_start_takes_back_the_cut_of_an_open_planner(flow):
    f = flow
    draft_with_no_gate(f)
    planner_answers_in_words(f)
    f.ok(f.post("/planning/start"), 201)
    f.until(lambda: planner_turns(f) and draft_card(f), "the planner's turn is over")
    run = next(lv for lv in f.c.app.state.runs.live.values() if lv.role_id == "planner")
    run.cut_by_person = True  # as a person's interrupt leaves it
    turns = len(planner_turns(f))
    f.ok(f.post("/planning/start"), 201)
    f.until(lambda: len(planner_turns(f)) > turns, "the planner got the plan")
    assert not run.cut_by_person


def test_asking_tells_the_open_pages(flow):
    draft_with_no_gate(flow)
    told = []
    bus = type("Bus", (), {"publish": lambda self, event: told.append(event)})()
    with flow.c.app.state.flow.conn() as c:
        out = plan.ask_for_draft(c, bus, "demo", "R-1", "po")
    assert [(e["kind"], e["event"], e["approval_id"]) for e in told] == [("approval", "created", out["approval_id"])]


@pytest.mark.parametrize("turn,paused,outbox,starting,po_wait,asks,at_work", [
    (True, False, [], False, set(), {}, True), (False, False, [], False, set(), {}, False),
    (False, True, [], False, set(), {}, True), (False, False, ["more"], False, set(), {}, True),
    (False, False, [], True, set(), {}, True), (False, False, [], False, {"AP-1"}, {}, True),
    (False, False, [], False, set(), {"Which?": None}, True),
], ids=["in a turn", "between turns", "cut by a rate limit", "a message still to send", "still starting",
        "waits for the PO", "waits for an answer"])
def test_which_open_runs_are_at_work(turn, paused, outbox, starting, po_wait, asks, at_work):
    run = type("Live", (), {"agent_id": "A-1", "turn_active": turn, "paused": paused, "outbox": outbox,
                            "po_wait": po_wait, "asks": asks})()

    class Mgr:
        live = {("demo", "RUN-1"): run}

        def pending_runs(self, pid):
            return {"RUN-1"} if starting else set()

        def busy_agents(self, pid):
            return {"A-1"}

        def turn_active(self, pid, run_id):
            return turn

    assert stall.working(Mgr(), "demo") == ({"A-1"} if at_work else set())


def test_a_lead_between_turns_is_not_said_to_be_deciding(flow):
    f = flow
    ready_task(f)
    stop_live_runs(f)
    write(f, "UPDATE task SET status = 'done' WHERE project_id = 'demo'")
    write(f, "INSERT INTO approval (project_id, id, uid, gate, title, status, configured_mode, mode, payload, created_at)"
             " VALUES ('demo', 'AP-L1', 'ul1', 'spec', 'Approve spec', 'open', 'lead', 'lead', '{}', '2026-01-01T00:00:00Z')")
    f.post("/lead")
    f.until(lambda: f.get("/next").json()["action"]["kind"] == "lead_waits", "the lead's turn is over")
    assert f.sql("SELECT 1 FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
                 " WHERE a.role_id = 'lead' AND r.status = 'running'")  # its run is open all the same


def test_starting_the_planner_after_a_give_up_ends_the_give_up(flow):
    f = flow
    ready_task(f)
    stop_live_runs(f)
    with f.c.app.state.flow.conn() as c:
        audit.record(c, "demo", "autopilot gave up", "autopilot", "planning", {"reason": "the planner failed"},
                     actor_type="moshpit", actor_id="moshpit")
        c.commit()
    f.ok(f.post("/planning/start"), 201)
    with f.c.app.state.flow.conn() as c:
        assert not autopilot.gave_up(c, "demo", "planning")


def test_dispatch_says_in_words_why_a_task_did_not_start(flow):
    f = flow
    tid = ready_task(f)[0]
    write(f, "UPDATE agent SET def_status = 'retired' WHERE project_id = 'demo' AND role_id = 'backend-dev'")
    [w] = f.ok(f.post("/build/dispatch"), 200)["waiting"]
    assert w["task_id"] == tid and w["reason"] and w["reason"] != w["code"]


def test_no_card_when_the_spec_is_approved(flow):
    f = flow
    ready_task(f, TWO_ITEMS)
    stop_live_runs(f)
    write(f, "UPDATE task SET status = 'spec' WHERE project_id = 'demo'")
    write(f, "UPDATE approval SET status = 'withdrawn' WHERE project_id = 'demo' AND gate = 'spec'")
    assert f.sql("SELECT status FROM spec WHERE item_id = 'R-1'")[0]["status"] == "approved"
    assert draft_card(f) is None


def test_no_card_while_an_approval_for_the_spec_is_open(flow):
    f = flow
    ready_task(f, TWO_ITEMS)
    stop_live_runs(f)
    write(f, "UPDATE spec SET status = 'draft' WHERE project_id = 'demo'")
    write(f, "UPDATE task SET status = 'spec' WHERE project_id = 'demo'")
    write(f, "UPDATE approval SET status = 'withdrawn' WHERE project_id = 'demo' AND gate = 'spec'")
    t2 = f.sql("SELECT id FROM task WHERE item_id = 'R-2'")[0]["id"]
    insert = ("INSERT INTO approval (project_id, id, uid, gate, title, task_id, status, configured_mode, mode, payload,"
              " created_at) VALUES ('demo', ?, ?, 'spec', 'Approve spec', ?, 'open', 'human', 'human', ?,"
              " '2026-01-01T00:00:00Z')")
    with f.c.app.state.flow.conn() as c:
        from moshpit.flow import stall
        assert {d["item"] for d in stall.draft_specs(c, "demo")} == {"R-1", "R-2"}  # both are drafts that block
        write(f, insert, "AP-S1", "us1", None, '{"item_id": "R-1"}')  # the first names its item and no task
        assert {d["item"] for d in stall.draft_specs(c, "demo")} == {"R-2"}
        write(f, insert, "AP-S2", "us2", t2, "{}")  # the second names only its task
        assert stall.draft_specs(c, "demo") == []  # both are asked for: the approvals card shows them
    assert draft_card(f) is None
