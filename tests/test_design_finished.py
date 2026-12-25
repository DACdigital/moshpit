"""In an autonomous project moshpit records when the designer has finished a version; Start works again on a
version that was not finished."""

import asyncio
import json
import threading

import pytest

from tests.fakes import result_msg
from tests.flow_env import MOCKUP, make_api
from tests.waiting import WAIT_S, hold_open


@pytest.fixture
def flow(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.sign_discovery()
        f.script.on["designer"] = draws
        yield f


async def draws(client, text, tools):
    await tools.design_write("home", MOCKUP, "Home")


def autonomous(f):
    f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "autonomous"}))


def markers(f):
    rows = f.sql("SELECT object_id, detail FROM audit_event WHERE action = 'design version finished' ORDER BY id")
    return [(r["object_id"], json.loads(r["detail"])["run"]) for r in rows]


def designer(f):
    return f.sql("SELECT status FROM agent WHERE role_id = 'designer'")[0]["status"]


def start(f):
    return f.ok(f.post("/design/start"), 201)["id"]


def turn_over(f, status="waiting"):
    f.until(lambda: designer(f) == status, f"designer {status}")


def stop(f, run):
    f.ok(f.post(f"/runs/{run}/stop"), 202)
    f.until(lambda: designer(f) == "stopped", "designer stopped")


@pytest.mark.parametrize("ends", ["turn", "done"])
def test_a_finished_turn_with_a_screen_marks_the_version(flow, ends):
    f = flow
    autonomous(f)
    if ends == "done":
        async def done(client, text, tools):
            await draws(client, text, tools)
            await tools.done("drawn", [])
        f.script.on["designer"] = done
    run = start(f)
    f.until(lambda: markers(f), "marked")
    assert markers(f) == [("v1", run)]


def test_a_second_turn_does_not_mark_the_version_again(flow):
    f = flow
    autonomous(f)
    run = start(f)
    turn_over(f)
    f.ok(f.post(f"/runs/{run}/messages", {"text": "bigger"}), 202)
    f.until(lambda: len([c for c in f.script.calls if c[0] == "designer"]) == 2, "second turn")
    turn_over(f)
    assert markers(f) == [("v1", run)]


def test_normal_mode_marks_nothing(flow):
    f = flow
    start(f)
    turn_over(f)
    assert markers(f) == []


def test_a_turn_without_a_screen_marks_nothing(flow):
    f = flow
    autonomous(f)

    async def talks(client, text, tools):
        pass

    f.script.on["designer"] = talks
    start(f)
    turn_over(f)
    assert markers(f) == []


def test_a_turn_that_ends_in_an_error_marks_nothing(flow):
    f = flow
    autonomous(f)
    script = f.sdk.behavior

    async def fails(client, text):
        async for m in script(client, text):
            if type(m).__name__ != "ResultMessage":
                yield m
        yield result_msg(subtype="error_during_execution", is_error=True)

    f.sdk.behavior = fails
    start(f)
    f.until(lambda: f.sql("SELECT 1 FROM audit_event WHERE action = 'wrote mockup'"), "screen")
    turn_over(f)
    f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "supervised"}))
    assert markers(f) == []


def test_a_turn_that_waits_for_the_po_marks_nothing(flow):
    f = flow
    autonomous(f)

    async def asks(client, text, tools):
        await draws(client, text, tools)
        await tools.ask_po("Which colour?", "c", ["red", "blue"], "red", True)

    f.script.on["designer"] = asks
    start(f)
    turn_over(f, "paused")
    assert markers(f) == []


@pytest.mark.parametrize("cut", ["interrupt", "redirect"])
def test_a_turn_a_person_cut_marks_nothing_and_the_next_one_does(flow, cut):
    f = flow
    autonomous(f)
    release, second, held = threading.Event(), threading.Event(), []

    async def slow(client, text, tools):
        await draws(client, text, tools)
        held.append(text)
        await hold_open(release if len(held) == 1 else second)

    f.script.on["designer"] = slow
    f.c.app.state.flow.feasibility_delay_s = 0  # the architect's turn ends while the designer's is held
    run = start(f)
    assert f.until(lambda: held, "turn held")
    f.until(lambda: f.sql("SELECT 1 FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
                          " WHERE a.role_id = 'architect' AND r.project_id = 'demo' AND r.created_at >="
                          " (SELECT MAX(created_at) FROM design_version)"), "architect asked")
    f.until(lambda: f.sql("SELECT status FROM agent WHERE role_id = 'architect'")[0]["status"] == "waiting", "answered")
    body = {"text": "stop that"} if cut == "redirect" else None
    f.ok(f.post(f"/runs/{run}/{cut}", body), 202)
    release.set()  # the cut turn ends now
    if cut == "interrupt":
        turn_over(f)
        autonomous(f)  # no switch: it was autonomous already
        assert markers(f) == []
        f.ok(f.post(f"/runs/{run}/messages", {"text": "go on"}), 202)
    f.until(lambda: len(held) == 2, "the next turn runs")
    assert markers(f) == []  # the cut turn is over and recorded nothing
    second.set()
    f.until(lambda: markers(f), "the next turn marks it")
    assert markers(f) == [("v1", run)]
    assert len([c for c in f.script.calls if c[0] == "designer"]) == 2


def test_a_redirect_whose_turn_end_comes_first_marks_nothing(flow):
    """The cut turn can end before the message is queued: then nothing waits in the outbox at its end."""
    f = flow
    autonomous(f)
    mgr = f.c.app.state.runs
    release, second, held = threading.Event(), threading.Event(), []

    async def slow(client, text, tools):
        await draws(client, text, tools)
        held.append(text)
        await hold_open(release if len(held) == 1 else second)

    f.script.on["designer"] = slow
    run = start(f)
    assert f.until(lambda: held, "turn held")
    real = mgr.adapter.interrupt

    async def over_at_once(handle):  # the adapter is the boundary: its turn end is handled before it returns
        await real(handle)
        release.set()
        while mgr.live[("demo", run)].turn_active:
            await asyncio.sleep(0.01)

    mgr.adapter.interrupt = over_at_once
    f.ok(f.post(f"/runs/{run}/redirect", {"text": "stop that"}), 202)
    f.until(lambda: len(held) == 2, "the next turn runs")
    assert markers(f) == []
    second.set()
    f.until(lambda: markers(f), "the next turn marks it")


def test_an_interrupt_between_turns_does_not_void_the_next_one(flow):
    f = flow
    autonomous(f)

    async def later(client, text, tools):
        if "draw now" in text:
            await draws(client, text, tools)

    f.script.on["designer"] = later
    run = start(f)
    turn_over(f)
    f.ok(f.post(f"/runs/{run}/interrupt"), 202)
    f.ok(f.post(f"/runs/{run}/messages", {"text": "draw now"}), 202)
    f.until(lambda: markers(f), "marked")


def test_start_is_refused_while_a_designer_is_still_starting(flow):
    f = flow
    mgr = f.c.app.state.runs
    stop(f, start(f))
    release, reached, out = threading.Event(), threading.Event(), []
    real = mgr.adapter.check

    async def held(seat):
        if not reached.is_set():
            reached.set()
            await hold_open(release)
        return await real(seat)

    mgr.auth_check, mgr.adapter.check = True, held
    t = threading.Thread(target=lambda: out.append(f.post("/design/start").status_code))
    t.start()
    try:
        assert reached.wait(WAIT_S)
        r = f.post("/design/start")
        assert r.status_code == 409 and r.json()["error"]["code"] == "DESIGN_STARTED", r.text
    finally:
        release.set()
        t.join(WAIT_S)
    assert out == [201]


def test_start_works_again_on_a_version_that_was_not_finished(flow):
    f = flow
    run = start(f)
    turn_over(f)
    r = f.post("/design/start")
    assert r.status_code == 409 and r.json()["error"]["code"] == "DESIGN_STARTED", r.text  # a designer is up
    stop(f, run)
    assert start(f) != run
    assert f.get("/design").json()["current"] == 1
    f.until(lambda: len([c for c in f.script.calls if c[0] == "designer"]) == 2, "asked again")
    assert [c[1] for c in f.script.calls if c[0] == "designer"][-1].startswith("Design for project")


def test_start_is_refused_on_a_finished_version(flow):
    f = flow
    autonomous(f)
    run = start(f)
    f.until(lambda: markers(f), "marked")
    stop(f, run)
    r = f.post("/design/start")
    assert r.status_code == 409 and r.json()["error"]["code"] == "DESIGN_STARTED", r.text


@pytest.mark.parametrize("decided", [None, "approve"])
def test_start_is_refused_on_a_version_with_a_gate(flow, decided):
    f = flow
    run = start(f)
    turn_over(f)
    stop(f, run)
    aid = f.ok(f.post("/design/approve"), 201)["approval"]["id"]
    if decided:
        f.ok(f.decide(aid, decided))
    assert f.post("/design/start").status_code == 409
    assert len([c for c in f.script.calls if c[0] == "designer"]) == 1


def test_switching_to_autonomous_marks_a_version_with_screens(flow):
    f = flow
    run = start(f)
    turn_over(f)
    autonomous(f)
    assert markers(f) == [("v1", run)]


@pytest.mark.parametrize("busy", ["in a turn", "waiting for the PO", "queued"])
def test_switching_while_the_designer_works_marks_nothing(flow, busy):
    f = flow
    release = threading.Event()

    async def works(client, text, tools):
        await draws(client, text, tools)
        if busy == "in a turn":
            await hold_open(release)
        elif busy == "waiting for the PO":
            await tools.ask_po("Which colour?", "c", ["red", "blue"], "red", True)

    f.script.on["designer"] = works
    run = start(f)
    f.until(lambda: f.sql("SELECT 1 FROM audit_event WHERE action = 'wrote mockup'"), "screen")
    if busy == "waiting for the PO":
        turn_over(f, "paused")
    elif busy == "queued":
        turn_over(f)
        stop(f, run)
        f.c.app.state.runs.global_cap = 0  # no free slot
        start(f)
    try:
        autonomous(f)
        assert markers(f) == []
    finally:
        release.set()


@pytest.mark.parametrize("version", ["no version", "no screens", "approved"])
def test_switching_marks_nothing_without_screens_to_finish(flow, version):
    f = flow
    if version != "no version":
        if version == "no screens":
            async def talks(client, text, tools):
                pass
            f.script.on["designer"] = talks
        run = start(f)
        turn_over(f)
        stop(f, run)
    if version == "approved":
        f.ok(f.decide(f.ok(f.post("/design/approve"), 201)["approval"]["id"]))
    autonomous(f)
    assert markers(f) == []
