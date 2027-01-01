"""A note or an answer for the planner is kept until a planner has it, and reaches one planner once."""

import threading

import pytest

from moshpit import stops
from tests.test_acceptance import acc  # noqa: F401  (acc is a fixture)
from tests.flow_env import PLAN
from tests.test_idle_runs import actions, ended, runs_of
from tests.waiting import WAIT_S, hold_open


@pytest.fixture(autouse=True)
def shorter_waits(monkeypatch):
    """A third of the usual limit. Each wait here ends in a second or two on working code. On broken code every test of
    the file waits to its limit, and with the usual one the file runs too long to say which tests failed."""
    monkeypatch.setattr("tests.waiting.WAIT_S", WAIT_S / 3)


BATCH = [{"question": "Which colour?", "why": "An invented toy.", "suggested_answer": "Red", "kind": "legal"}]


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
                await tools.ask_po("Which colour?", "An invented toy.", ["Red", "Blue"], "Red", False, "legal",
                                   why="The colour decides the label.",
                                   option_effects=["Red: ship the red label.", "Blue: ship the blue label."])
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
        await hold_open(release, WAIT_S)  # the full limit: the slot must outlast the shorter waits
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


@pytest.mark.parametrize("asked", ["ask_po", "batch"])
@pytest.mark.parametrize("way", ["rejected", "the suggestion"])
def test_an_answer_that_changes_nothing_starts_no_new_planner(acc, way, asked):
    f = acc
    prompts = asking_planner(f, asked)
    q = open_questions(f)[0]["id"]
    f.ok(f.decide(q, "reject") if way == "rejected" else f.decide(q, "answer", answer="Red"))
    f.until(lambda: not f.c.app.state.flow.background, "the answer was handled")
    f.c.portal.call(f.c.app.state.flow.drain_start_queue)
    assert len(runs_of(f, "planner")) == 1 and kept(f) == [] and len(prompts) == 1


@pytest.mark.parametrize("asked", ["ask_po", "batch"])
@pytest.mark.parametrize("answer, note", [(None, "ask the team"), ("Red", "but only on Mondays")],
                         ids=["rejected with a note", "the suggestion with a note"])
def test_a_note_on_an_answer_that_changes_nothing_still_reaches_a_planner(acc, answer, note, asked):
    f = acc
    prompts = asking_planner(f, asked)
    q = open_questions(f)[0]["id"]
    f.ok(f.decide(q, "answer", answer=answer, note=note) if answer else f.decide(q, "reject", note=note))
    f.until(lambda: len(prompts) == 2, "a planner was started")
