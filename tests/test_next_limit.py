"""The home card names the usage limit when every queued run waits for it, and the busy count names only what runs."""

import threading
from datetime import UTC, datetime, timedelta

import pytest

from tests.flow_env import noop
from tests.waiting import hold_open

TWO = {"milestones": [{"id": "M1", "name": "Core", "items": [
    {"id": "R-1", "title": "Add", "spec": "1. add works.",
     "tasks": [{"title": "Add", "owns": ["add.py"], "description": "a", "role": "backend-dev"}]},
    {"id": "R-2", "title": "Page", "spec": "1. page works.",
     "tasks": [{"title": "Page", "owns": ["page.tsx"], "description": "c", "role": "frontend-dev"}]}]}]}


@pytest.fixture
def api(build_api):
    client, f = build_api()
    with client:
        yield f


@pytest.fixture
def two(build_api):
    client, f = build_api()
    with client:

        async def planner(c, text, tools):
            await tools.plan_write(TWO)

        f.script.on["planner"] = planner
        for role in ("backend-dev", "frontend-dev"):
            f.script.on[role] = noop
        f.ok(f.post("/planning/start"), 201)
        f.until(lambda: len(f.approvals("spec")) == 2, "spec gates")
        for a in f.approvals("spec"):
            f.ok(f.decide(a["id"]))
        yield f


def ids(f):
    return [t["id"] for t in f.get("/tasks").json()["items"]]


def seed_limit(mgr, utilization=0.99, hours=30):
    """The seat reading the limit machinery sees: a window over the queue point with a reset ahead."""
    reset = (datetime.now(UTC) + timedelta(hours=hours)).timestamp()
    mgr.seats["default"] = {"windows": {"five_hour": {"utilization": utilization, "resets_at": reset}}}
    return reset


def day_of(at):
    """The date the card promises, in the local clock convention of the stop lines."""
    d = datetime.fromtimestamp(at)
    return f"{d.day} {d:%b}, {d:%H:%M}"


def test_the_card_says_the_limit_holds_the_queue_and_when_it_goes_on(api):
    f = api
    mgr = f.c.app.state.runs
    reset = seed_limit(mgr)
    f.ok(f.post("/planning/start"), 201)
    assert mgr.queued()
    n = f.get("/next").json()
    assert n["action"]["kind"] == "wait"
    assert n["action"]["title"] == "Waiting for the usage limit."
    assert n["action"]["detail"] == f"Goes on by itself on {day_of(reset)}."
    assert n["action"]["count"] == 1
    assert n["waiting_on"] == "agents"


def test_one_running_and_one_queued_at_the_limit_reads_two_agents(two):
    f = two
    mgr = f.c.app.state.runs
    release = threading.Event()

    async def busy(client, text, tools):
        await hold_open(release)

    f.script.on["backend-dev"] = busy
    t1, t2 = ids(f)
    f.ok(f.post("/runs", {"agent_id": "A-05", "task_id": t1}))
    seed_limit(mgr)
    f.ok(f.post("/runs", {"agent_id": "A-06", "task_id": t2}))
    assert mgr.queued()
    try:
        n = f.get("/next").json()
        assert n["action"]["kind"] == "wait"
        assert n["action"]["title"] == "Nothing for you. 2 agents are on it."
        assert n["action"]["count"] == 2
        assert n["waiting_on"] == "agents"
    finally:
        release.set()


def test_queued_for_a_seat_rather_than_the_limit_has_no_date(two):
    f = two
    mgr = f.c.app.state.runs
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET max_parallel_agents = 1 WHERE id = 'demo'")
        c.commit()
    release = threading.Event()

    async def busy(client, text, tools):
        await hold_open(release)

    f.script.on["backend-dev"] = busy
    t1, t2 = ids(f)
    f.ok(f.post("/runs", {"agent_id": "A-05", "task_id": t1}))
    f.ok(f.post("/runs", {"agent_id": "A-06", "task_id": t2}))
    assert mgr.queued()
    try:
        n = f.get("/next").json()
        assert n["action"]["kind"] == "wait"
        assert n["action"]["title"] == "Nothing for you. 2 agents are on it."
        assert n["action"]["count"] == 2
        assert "usage limit" not in n["action"]["detail"]
    finally:
        release.set()


def test_a_limit_with_no_reset_time_promises_no_date(api):
    f = api
    mgr = f.c.app.state.runs
    mgr.seats["default"] = {"windows": {"five_hour": {"utilization": 0.99}}}
    f.ok(f.post("/planning/start"), 201)
    assert mgr.queued()
    n = f.get("/next").json()
    assert n["action"]["kind"] == "wait"
    assert n["action"]["title"] == "Waiting for the usage limit."
    assert n["action"]["detail"] == "Goes on by itself when the usage limit resets."
    assert n["action"]["count"] == 1


def test_a_limit_that_passed_leaves_the_queued_run_counted_once(api):
    f = api
    mgr = f.c.app.state.runs
    seed_limit(mgr)
    f.ok(f.post("/planning/start"), 201)
    assert mgr.queued()
    mgr.seats["default"]["windows"]["five_hour"]["utilization"] = 0.10  # a fresh reading after the reset
    n = f.get("/next").json()
    assert n["action"]["kind"] == "wait"
    assert n["action"]["title"] == "Nothing for you. 1 agent is on it."
    assert n["action"]["count"] == 1
    assert "usage limit" not in n["action"]["detail"]


def test_a_paused_project_keeps_the_busy_line_not_the_limit_card(api):
    f = api
    mgr = f.c.app.state.runs
    f.ok(f.post("/build/dispatcher/pause", {"reason": "the seat is near its limit"}))
    seed_limit(mgr)
    f.ok(f.post("/planning/start"), 201)
    assert mgr.queued()
    n = f.get("/next").json()
    assert n["action"]["kind"] == "wait"
    assert n["action"]["title"] == "Nothing for you. 1 agent is on it."
    assert n["action"]["count"] == 1
    assert n["waiting_on"] == "agents"


def test_a_reset_that_already_passed_is_not_the_promised_one(api):
    f = api
    mgr = f.c.app.state.runs
    future = (datetime.now(UTC) + timedelta(hours=30)).timestamp()
    past = datetime.now(UTC).timestamp() - 3600
    mgr.seats["default"] = {"windows": {"five_hour": {"utilization": 0.99, "resets_at": past},
                                        "daily": {"utilization": 0.99, "resets_at": future}}}
    f.ok(f.post("/planning/start"), 201)
    assert mgr.queued()
    n = f.get("/next").json()
    assert n["action"]["kind"] == "wait"
    assert n["action"]["title"] == "Waiting for the usage limit."
    assert n["action"]["detail"] == f"Goes on by itself on {day_of(future)}."