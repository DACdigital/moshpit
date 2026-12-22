"""A Discovery chat message is never shown as delivered when no agent took it: it shows as queued while moshpit still
holds it and as not delivered once nothing does (the run ended, the send failed, the server restarted).

Real app, fake SDK client, scripted agents. No network."""

import asyncio
import itertools
import threading

import pytest
from claude_agent_sdk import AssistantMessage, TextBlock

from moshpit.runs.manager import RunError
from tests.fakes import init_msg, result_msg, text_msg
from tests.flow_env import make_api
from tests.run_env import Env
from tests.test_runs import handoff_behavior, hang_behavior, run
from tests.waiting import hold_open

PAUSED_UNTIL = 4_000_000_000  # far in the future: the seat stays paused until a test lifts it


@pytest.fixture
def flow(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        yield f


def mine(f, text):
    """The chat item of the human message `text`, None while the chat does not show it."""
    return next((i for i in f.get("/discovery/messages").json()["items"]
                 if i["from"] == "human" and i["text"] == text), None)


def shows(f, text, delivery):
    def cond():
        if not (item := mine(f, text)):
            return False
        assert "delivery" in item, "the chat does not say whether a message was delivered"
        return item["delivery"] == delivery

    return f.until(cond, f"{text!r} shows {delivery}")


def send(f, text, to="analyst"):
    return f.ok(f.post("/discovery/messages", {"text": text, "to": to}), 202)


def pause_seat(f, until=PAUSED_UNTIL):
    f.c.app.state.runs.seats["default"] = {"windows": {}, "paused_until": until}


def test_a_message_an_agent_took_has_no_delivery_mark(flow):
    send(flow, "first")
    shows(flow, "first", {})
    send(flow, "second")
    shows(flow, "second", {})


def test_a_message_to_a_paused_agent_is_queued_and_delivered_later(flow):
    f = flow
    send(f, "first")
    shows(f, "first", {})
    pause_seat(f)
    send(f, "while paused")
    shows(f, "while paused", {"analyst": "queued"})
    pause_seat(f, None)
    send(f, "after the pause")  # the older queue goes out first
    shows(f, "while paused", {})
    assert any("while paused" in text for role, text in f.script.calls if role == "analyst")


def test_a_queued_message_of_a_stopped_run_is_not_delivered(flow):
    f = flow
    release = threading.Event()

    async def busy(client, text, tools):
        await hold_open(release)

    f.script.on["analyst"] = busy
    try:
        run_id = send(f, "first")["run_ids"]["analyst"]
        f.until(lambda: f.script.calls, "the analyst turn runs")
        send(f, "during the turn")
        shows(f, "during the turn", {"analyst": "queued"})
        f.ok(f.post(f"/runs/{run_id}/stop"), 202)
        release.set()
        shows(f, "during the turn", {"analyst": "not_delivered"})
    finally:
        release.set()


def test_a_message_that_starts_a_queued_run_shows_in_the_chat(flow):
    f = flow
    pause_seat(f)
    send(f, "first")
    shows(f, "first", {"analyst": "queued"})


def test_both_says_which_agent_did_not_get_the_message(flow):
    f = flow
    pause_seat(f)
    send(f, "first", "architect")
    r = send(f, "second", "both")  # the architect has a queued run already, the analyst does not
    assert list(r["failed"]) == ["architect"] and "analyst" in r["run_ids"]
    shows(f, "second", {"analyst": "queued", "architect": "not_delivered"})


def test_a_send_no_agent_accepts_stays_an_error(flow):
    f = flow
    pause_seat(f)
    send(f, "first", "architect")
    r = f.post("/discovery/messages", {"text": "again", "to": "architect"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "AGENT_BUSY"


def test_a_restart_shows_a_held_message_as_not_delivered(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        send(f, "first")
        shows(f, "first", {})
        pause_seat(f)
        send(f, "held")
        shows(f, "held", {"analyst": "queued"})
    client, f = make_api(tmp_path, repo, monkeypatch, existing_project=True)
    with client:
        shows(f, "held", {"analyst": "not_delivered"})
        assert mine(f, "first")["delivery"] == {}


@pytest.mark.parametrize("moving", ["appears", "leaves"])
def test_a_message_that_moves_while_the_chat_is_read_shows_queued(flow, moving):
    f = flow
    send(f, "first")
    shows(f, "first", {})
    pause_seat(f)
    send(f, "held")
    shows(f, "held", {"analyst": "queued"})
    mgr = f.c.app.state.runs
    held = mgr.held_refs()
    reads = itertools.cycle([set(), held] if moving == "appears" else [held, set()])  # before and after the events
    mgr.held_refs = lambda: set(next(reads))
    assert mine(f, "held")["delivery"] == {"analyst": "queued"}


def test_sending_again_takes_the_mark_off_the_old_message(flow):
    f = flow
    send(f, "first")
    shows(f, "first", {})
    fail_once(f.c.app.state.runs.adapter, OSError("broken pipe"))
    send(f, "lost")
    shows(f, "lost", {"analyst": "not_delivered"})
    old = mine(f, "lost")["id"]
    f.ok(f.post("/discovery/messages", {"text": "lost", "to": "analyst", "replaces": old}), 202)
    f.until(lambda: [i["delivery"] for i in f.get("/discovery/messages").json()["items"]
                     if i["from"] == "human" and i["text"] == "lost"] == [{}, {}], "neither shows a mark")


def test_a_resend_only_takes_the_marks_it_carries(flow):
    f = flow
    pause_seat(f)
    send(f, "first", "architect")
    send(f, "second", "both")
    marks = {"analyst": "queued", "architect": "not_delivered"}
    shows(f, "second", marks)
    old = mine(f, "second")["id"]
    refused = f.post("/discovery/messages", {"text": "second", "to": "architect", "replaces": old})
    assert refused.status_code == 409 and mine(f, "second")["delivery"] == marks
    assert mine(f, "second")["delivery"] == marks


def test_a_resend_to_one_agent_keeps_the_other_marks(flow):
    f = flow
    send(f, "first", "both")
    shows(f, "first", {})
    fail_once(f.c.app.state.runs.adapter, OSError("broken pipe"))
    send(f, "lost analyst")
    shows(f, "lost analyst", {"analyst": "not_delivered"})
    old = mine(f, "lost analyst")["id"]
    f.ok(f.post("/discovery/messages", {"text": "to the other", "to": "architect", "replaces": old}), 202)
    assert mine(f, "lost analyst")["delivery"] == {"analyst": "not_delivered"}  # the analyst got no new copy
    pause_seat(f)
    send(f, "held")
    shows(f, "held", {"analyst": "queued"})
    f.ok(f.post("/discovery/messages", {"text": "again", "to": "analyst", "replaces": mine(f, "held")["id"]}), 202)
    assert mine(f, "held")["delivery"] == {"analyst": "queued"}  # still on its way: a resend hides only a lost one


def test_a_background_send_that_gives_up_tells_the_page(flow):
    f = flow
    send(f, "first")
    shows(f, "first", {})
    bus, told = f.c.app.state.bus, []
    publish = bus.publish

    def watch(event):
        if event["kind"] == "discovery" and event.get("run_id") is None:
            told.append(event)
        publish(event)

    bus.publish = watch
    pause_seat(f)
    send(f, "held")
    shows(f, "held", {"analyst": "queued"})
    assert told == []  # a message that still waits needs no refresh
    pause_seat(f, None)
    send(f, "flush")
    shows(f, "flush", {})
    fail_once(f.c.app.state.runs.adapter, OSError("broken pipe"))
    send(f, "lost")
    f.until(lambda: told, "the page is told")
    assert mine(f, "lost")["delivery"] == {"analyst": "not_delivered"}


# the manager: what it holds, and when it says an agent took it -------------------------------------

@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    yield e
    e.close()


def taken(env, rid):
    return [ref for ev in env.events(rid, "system") if ev["event"] == "chat_delivered" for ref in ev["chat"]]


@pytest.mark.parametrize("start", ["at once", "from the queue"])
def test_a_message_is_held_while_its_run_launches(env, start):
    env.sdk.behavior = hang_behavior()
    env.mgr.auth_check = True
    check = env.mgr.adapter.check
    checking, go_on = asyncio.Event(), asyncio.Event()

    async def slow_check(seat):
        checking.set()
        await go_on.wait()
        return await check(seat)

    env.mgr.adapter.check = slow_check
    analyst = env.q("SELECT id FROM agent WHERE project_id = 'demo' AND role_id = 'analyst'")[0]["id"]

    async def go():
        if start == "from the queue":
            env.mgr.seats["default"] = {"windows": {}, "paused_until": env.now + 100}
            await env.mgr.start_phase_run("demo", analyst, "go", refs=["r1"])
            env.mgr.seats["default"]["paused_until"] = None
            launch = asyncio.create_task(env.mgr._drain())
        else:
            launch = asyncio.create_task(env.mgr.start_phase_run("demo", analyst, "go", refs=["r1"]))
        reached = asyncio.create_task(checking.wait())
        await asyncio.wait({reached, launch}, return_when=asyncio.FIRST_COMPLETED)
        if launch.done():
            await launch  # it broke before the seat check: raise here, do not wait for a check that never comes
        assert checking.is_set() and env.mgr.held_refs() == {"r1"}
        go_on.set()
        await launch
        assert env.mgr.held_refs() == {"r1"}  # in the live run now, the worker has not answered
        await env.mgr.stop_all()

    run(go())


def test_the_seat_resume_delivers_a_held_message(env):
    async def behavior(client, text):
        yield init_msg()
        await client._gate.wait()
        yield text_msg("ok")
        yield result_msg()

    env.sdk.behavior = behavior
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.sdk.clients)
        await env.mgr._pause_seat("default", env.now + 10)
        assert await env.mgr.send_message("demo", "A-05.1", "held", ref="r1")
        assert env.mgr.held_refs() == {"r1"}
        await env.until(lambda: taken(env, "A-05.1") == ["r1"])
        with pytest.raises(RunError):  # a send with no chat ref keeps its refusal
            env.mgr.seats["default"]["paused_until"] = env.now + 100
            await env.mgr.send_message("demo", "A-05.1", "plain")
        await env.mgr.stop_all()

    run(go())


def test_a_held_message_goes_with_the_handoff(env):
    env.sdk.behavior = handoff_behavior()
    env.sdk.contexts[:] = [{"totalTokens": 800, "maxTokens": 1000, "percentage": 80.0},
                           {"totalTokens": 820, "maxTokens": 1000, "percentage": 82.0},
                           {"totalTokens": 100, "maxTokens": 400, "percentage": 25.0}]
    tid = env.task()

    seen, publish = [], env.bus.publish

    def watch(event):
        if event.get("payload", {}).get("event") == "handoff":
            seen.append(env.mgr.held_refs())  # the old run has ended, the fresh one is not queued yet
        publish(event)

    env.bus.publish = watch

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.mgr.request_handoff("demo", "A-05.1")  # the turn still runs: the queue waits for the fresh session
        await env.mgr.send_message("demo", "A-05.1", "held", ref="r1")
        await env.until(lambda: env.q("SELECT 1 FROM run WHERE id = 'A-05.2' AND status = 'finished'"))
        assert (taken(env, "A-05.1"), taken(env, "A-05.2")) == ([], ["r1"])
        assert env.mgr.held_refs() == set() and seen == [{"r1"}]

    run(go())


# a send that fails leaves no trace of a delivery ----------------------------------------------------

def fail_once(adapter, error):
    """The worker boundary refuses the next send."""
    real = adapter.send

    async def send(handle, text):
        adapter.send = real
        raise error

    adapter.send = send


def test_a_send_the_worker_refuses_outright_is_not_delivered(flow):
    f = flow
    send(f, "first")
    shows(f, "first", {})
    fail_once(f.c.app.state.runs.adapter, OSError("broken pipe"))
    send(f, "refused")
    shows(f, "refused", {"analyst": "not_delivered"})
    send(f, "next")  # its answer must not count for the refused one
    shows(f, "next", {})
    assert mine(f, "refused")["delivery"] == {"analyst": "not_delivered"}


@pytest.mark.parametrize("state", ["sent at once", "from the queue", "at the seat resume"])
def test_a_message_whose_send_failed_stays_held_and_counts_once(env, state):
    async def behavior(client, text):
        yield init_msg()
        if len(client.prompts) == 1:
            await client._gate.wait()
        yield text_msg("ok")
        yield result_msg()

    env.sdk.behavior = behavior
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.sdk.clients)
        if state == "sent at once":
            env.sdk.clients[0]._gate.set()
            await env.until(lambda: env.events("A-05.1", "turn_end"))
        fail_once(env.mgr.adapter, RuntimeError("busy"))
        if state == "at the seat resume":
            await env.mgr._pause_seat("default", env.now + 10)
            await env.mgr.send_message("demo", "A-05.1", "held", ref="r1")
        else:
            await env.mgr.send_message("demo", "A-05.1", "held", ref="r1")
            env.sdk.clients[0]._gate.set()
        if state != "sent at once":  # a direct send queues without an error event
            await env.until(lambda: env.events("A-05.1", "error"))
        await env.settle()
        # a turn that does not carry the message is answered while it still waits: it must not count
        ended = len(env.events("A-05.1", "turn_end"))
        await env.until(lambda: not env.mgr.live[("demo", "A-05.1")].turn_active)
        await env.mgr.request_handoff("demo", "A-05.1")
        await env.until(lambda: len(env.events("A-05.1", "turn_end")) > ended)
        assert taken(env, "A-05.1") == [] and env.mgr.held_refs() == {"r1"}
        await env.mgr.stop_all()

    run(go())


def test_a_turn_cut_by_the_seat_pause_keeps_its_message(env):
    async def behavior(client, text):
        yield init_msg()
        if text == "held":  # the pause cuts this turn: no answer, a failed turn end
            await client._gate.wait()
            yield result_msg(subtype="error_during_execution", is_error=True)
            return
        yield text_msg("ok")
        yield result_msg()

    env.sdk.behavior = behavior
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.events("A-05.1", "turn_end"))
        await env.mgr.send_message("demo", "A-05.1", "held", ref="r1")
        await env.mgr._pause_seat("default", env.now + 10)
        await env.until(lambda: taken(env, "A-05.1") == ["r1"])
        assert len([e for e in env.events("A-05.1", "system") if e["event"] == "chat_delivered"]) == 1
        await env.mgr.stop_all()

    run(go())


# a send the adapter accepted is not yet a delivery: the worker has to answer it ---------------------

@pytest.mark.parametrize("reply", ["failed turn", "error text"])
def test_a_message_the_worker_never_answered_is_not_delivered(flow, reply):
    f = flow
    send(f, "first")
    shows(f, "first", {})

    async def broken(client, text):
        if reply == "error text":  # the API's error arrives as the reply text
            yield AssistantMessage(content=[TextBlock(text="API Error")], model="m", error="server_error")
        yield result_msg(subtype="error_during_execution", is_error=True)

    f.sdk.clients[-1].behavior = broken
    send(f, "lost in the worker")
    shows(f, "lost in the worker", {"analyst": "not_delivered"})
