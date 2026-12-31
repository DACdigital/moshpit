"""The home card names the usage limit when every queued run waits for it, promises the time the run can really go
on, counts only the agents that run on the busy line, and a paused dispatcher names itself."""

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

BOX = "demo:\n  models:\n    endpoints:\n      box: {url: 'http://127.0.0.1:9', context: 300000}\n"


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


def at(hours):
    """A timestamp `hours` ahead, the way the meter stamps its resets."""
    return (datetime.now(UTC) + timedelta(hours=hours)).timestamp()


def seed_limit(mgr, utilization=0.99, hours=30):
    """The seat reading the limit machinery sees: a window over the queue point with a reset ahead."""
    reset = at(hours)
    mgr.seats["default"] = {"windows": {"five_hour": {"utilization": utilization, "resets_at": reset}}}
    return reset


def local_box(f):
    """Register the `box` endpoint, so a run on a local model of it passes the start check."""
    data = f.c.app.state.runs.data_dir
    data.mkdir(parents=True, exist_ok=True)
    (data / "integrations.yaml").write_text(BOX)


def set_model(f, agent_id, model):
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE agent SET model = ? WHERE project_id = 'demo' AND id = ?", (model, agent_id))
        c.commit()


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
    assert n["action"]["title"] == "Waiting for the usage limit"
    assert n["action"]["detail"] == f"Goes on by itself on {day_of(reset)}."
    assert n["action"]["count"] == 1
    assert n["waiting_on"] == "agents"
    assert n["action"].get("on_break") is True  # the small line above the heading: the project waits, nothing plays


def test_one_running_and_one_queued_at_the_limit_reads_one_agent(two):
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
        assert n["action"]["title"] == "Nothing for you. 1 agent is on it."
        assert n["action"]["count"] == 1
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
        assert n["action"]["title"] == "Nothing for you. 1 agent is on it."
        assert n["action"]["count"] == 1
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
    assert n["action"]["title"] == "Waiting for the usage limit"
    assert n["action"]["detail"] == "Goes on by itself when the usage limit resets."
    assert n["action"]["count"] == 1


def test_a_limit_that_passed_lets_the_run_go_and_the_busy_line_counts_it(api):
    f = api
    mgr = f.c.app.state.runs
    release = threading.Event()

    async def busy(client, text, tools):
        await hold_open(release)

    f.script.on["planner"] = busy
    seed_limit(mgr)
    f.ok(f.post("/planning/start"), 201)
    assert mgr.queued()
    assert f.get("/next").json()["action"]["title"] == "Waiting for the usage limit"
    mgr.seats["default"]["windows"]["five_hour"]["utilization"] = 0.10  # a fresh reading after the reset
    n = f.get("/next").json()
    assert n["action"]["title"] == "Waiting to start"  # under the limit and not woken yet: a wait card names the start, the idle cards stay away
    assert n["action"]["detail"] == "It starts by itself as soon as there is room."
    assert n["action"].get("on_break") is True
    f.c.portal.call(mgr.wake_queue)  # the reset wakes the dispatcher: the queued run starts
    f.until(lambda: "1 agent is on it" in f.get("/next").json()["action"]["title"], "the run starts")
    n = f.get("/next").json()
    assert n["action"]["kind"] == "wait"
    assert n["action"]["title"] == "Nothing for you. 1 agent is on it."
    assert n["action"]["count"] == 1
    assert "usage limit" not in n["action"]["detail"]
    assert "on_break" not in n["action"]  # the break mark stays on the two wait cards, not on the busy line
    release.set()


def test_a_paused_dispatcher_keeps_its_own_card_not_the_limit_card(api):
    f = api
    mgr = f.c.app.state.runs
    f.ok(f.post("/build/dispatcher/pause", {"reason": "the seat is near its limit"}))
    seed_limit(mgr)
    f.ok(f.post("/planning/start"), 201)
    assert mgr.queued()
    n = f.get("/next").json()
    assert n["action"]["kind"] == "wait"
    assert n["action"]["title"] == "Dispatcher is paused."
    assert n["action"]["detail"] == "Resume the dispatcher to let the queue go on."
    assert n["action"]["count"] == 1
    assert n["waiting_on"] == "you"


def test_a_reset_that_already_passed_is_not_the_promised_one(api):
    f = api
    mgr = f.c.app.state.runs
    future = at(30)
    past = datetime.now(UTC).timestamp() - 3600
    mgr.seats["default"] = {"windows": {"five_hour": {"utilization": 0.99, "resets_at": past},
                                        "daily": {"utilization": 0.99, "resets_at": future}}}
    f.ok(f.post("/planning/start"), 201)
    assert mgr.queued()
    n = f.get("/next").json()
    assert n["action"]["kind"] == "wait"
    assert n["action"]["title"] == "Waiting for the usage limit"
    assert n["action"]["detail"] == f"Goes on by itself on {day_of(future)}."


def test_a_window_under_the_limit_is_not_the_promised_one(api):
    f = api
    mgr = f.c.app.state.runs
    early, late = at(1), at(30)
    mgr.seats["default"] = {"windows": {"five_hour": {"utilization": 0.2, "resets_at": early},
                                        "seven_day": {"utilization": 0.99, "resets_at": late}}}
    f.ok(f.post("/planning/start"), 201)
    assert mgr.queued()
    n = f.get("/next").json()
    assert n["action"]["title"] == "Waiting for the usage limit"
    assert n["action"]["detail"] == f"Goes on by itself on {day_of(late)}."  # the early one is under the limit


def test_two_windows_over_the_limit_promises_the_later_reset(api):
    f = api
    mgr = f.c.app.state.runs
    early, late = at(1), at(30)
    mgr.seats["default"] = {"windows": {"five_hour": {"utilization": 0.9, "resets_at": early},
                                        "seven_day": {"utilization": 0.99, "resets_at": late}}}
    f.ok(f.post("/planning/start"), 201)
    assert mgr.queued()
    n = f.get("/next").json()
    assert n["action"]["title"] == "Waiting for the usage limit"
    assert n["action"]["detail"] == f"Goes on by itself on {day_of(late)}."  # the run waits for both to reset


def test_an_under_limit_late_reset_does_not_delay_the_promised_early_one(api):
    f = api
    mgr = f.c.app.state.runs
    early, late = at(2), at(50)
    mgr.seats["default"] = {"windows": {"five_hour": {"utilization": 0.99, "resets_at": early},
                                        "seven_day": {"utilization": 0.1, "resets_at": late}}}
    f.ok(f.post("/planning/start"), 201)
    assert mgr.queued()
    n = f.get("/next").json()
    assert n["action"]["title"] == "Waiting for the usage limit"
    assert n["action"]["detail"] == f"Goes on by itself on {day_of(early)}."  # the late one is under the limit


def test_a_window_without_a_utilization_reading_is_not_the_promised_one(api):
    f = api
    mgr = f.c.app.state.runs
    reset = at(30)
    mgr.seats["default"] = {"windows": {"five_hour": {"utilization": None, "resets_at": at(1)},
                                        "seven_day": {"utilization": 0.99, "resets_at": reset}}}
    f.ok(f.post("/planning/start"), 201)
    assert mgr.queued()
    n = f.get("/next").json()
    assert n["action"]["title"] == "Waiting for the usage limit"
    assert n["action"]["detail"] == f"Goes on by itself on {day_of(reset)}."  # the unread window promises nothing


def test_two_seats_promises_the_earliest_of_the_latest_resets(two):
    f = two
    mgr = f.c.app.state.runs
    local_box(f)
    set_model(f, "A-06", "local:box/qwen")
    early, middle, late = at(1), at(5), at(30)
    mgr.seats["default"] = {"windows": {"five_hour": {"utilization": 0.99, "resets_at": early},
                                        "seven_day": {"utilization": 0.99, "resets_at": late}}}
    mgr.seats["local:box"] = {"windows": {"five_hour": {"utilization": 0.99, "resets_at": middle}}}
    t1, t2 = ids(f)
    f.ok(f.post("/runs", {"agent_id": "A-05", "task_id": t1}))
    f.ok(f.post("/runs", {"agent_id": "A-06", "task_id": t2}))
    assert len(mgr.queued()) == 2  # both seats are over the limit: neither run starts
    n = f.get("/next").json()
    assert n["action"]["title"] == "Waiting for the usage limit"
    # the default seat's latest reset is the late one, the local seat's is the middle one: the earliest goes on first
    assert n["action"]["detail"] == f"Goes on by itself on {day_of(middle)}."


def test_a_local_model_run_beside_a_running_seat_counts_only_the_runner(two):
    f = two
    mgr = f.c.app.state.runs
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET max_parallel_agents = 1 WHERE id = 'demo'")
        c.commit()
    local_box(f)
    set_model(f, "A-06", "local:box/qwen")
    release = threading.Event()

    async def busy(client, text, tools):
        await hold_open(release)

    f.script.on["backend-dev"] = busy
    t1, t2 = ids(f)
    f.ok(f.post("/runs", {"agent_id": "A-05", "task_id": t1}))
    f.ok(f.post("/runs", {"agent_id": "A-06", "task_id": t2}))  # queued behind the seat's capacity, not the limit
    assert mgr.queued()
    try:
        n = f.get("/next").json()
        assert n["action"]["kind"] == "wait"
        assert n["action"]["title"] == "Nothing for you. 1 agent is on it."
        assert n["action"]["count"] == 1
        assert "usage limit" not in n["action"]["detail"]
    finally:
        release.set()


def test_a_paused_seat_promises_its_pause_when_the_pause_is_the_later_one(api):
    f = api
    mgr = f.c.app.state.runs
    reset, pause = at(6), at(12)
    mgr.seats["default"] = {"windows": {"five_hour": {"utilization": 0.99, "resets_at": reset}},
                            "paused_until": pause}
    f.ok(f.post("/planning/start"), 201)
    assert mgr.queued()
    n = f.get("/next").json()
    assert n["action"]["title"] == "Waiting for the usage limit"
    assert n["action"]["detail"] == f"Goes on by itself on {day_of(pause)}."  # the seat goes on at the later of the two


def test_a_check_running_hides_the_limit_card_and_shows_the_check(two):
    f = two
    mgr = f.c.app.state.runs
    seed_limit(mgr)
    t1, t2 = ids(f)
    f.ok(f.post("/runs", {"agent_id": "A-05", "task_id": t1}))
    f.ok(f.post("/runs", {"agent_id": "A-06", "task_id": t2}))  # both queued at the limit: no ready task takes the card
    assert len(mgr.queued()) == 2
    f.c.app.state.flow.checking[("demo", t2)] = "tests"  # a check of T-2 runs while the queue waits for the limit
    n = f.get("/next").json()
    assert n["action"]["kind"] == "wait"
    assert n["action"]["title"] == f"Nothing for you. moshpit is running the tests for {t2}."
    assert n["action"]["count"] == 1
    assert n["waiting_on"] == "agents"
    assert "usage limit" not in n["action"]["title"]


def test_a_check_beside_a_running_agent_counts_the_agent_only(two):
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
    f.ok(f.post("/runs", {"agent_id": "A-06", "task_id": t2}))  # queued behind the capacity: no ready task takes the card
    assert mgr.queued()
    f.c.app.state.flow.checking[("demo", t2)] = "merge check"
    try:
        n = f.get("/next").json()
        assert n["action"]["kind"] == "wait"
        assert n["action"]["title"] == "Nothing for you. 1 agent is on it."
        assert n["action"]["count"] == 1
    finally:
        release.set()