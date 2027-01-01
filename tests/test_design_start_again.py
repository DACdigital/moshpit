"""Start on an existing design version, and a switch to autonomous."""

import asyncio
import threading

import pytest

from tests.fakes import rate_limit_msg
from tests.test_design_gate import feasibility_asked
from tests.test_design_finished import flow, draws, autonomous, markers, designer, start, turn_over, stop, turn_ended  # noqa: F401  (flow is a fixture)
from tests.waiting import WAIT_S, hold_open


def test_start_is_refused_while_a_designer_is_still_starting(flow):
    f = flow
    mgr = f.c.app.state.runs
    run = start(f)
    turn_over(f)
    stop(f, run)
    feasibility_asked(f)  # the saved screen asks the architect in the background: its run must not take the hold
    release, reached, waiting, out, again = threading.Event(), threading.Event(), threading.Event(), [], []
    real = mgr.adapter.check

    async def held(seat):
        if not reached.is_set():
            reached.set()
            await hold_open(release)
        return await real(seat)

    class StepLock(asyncio.Lock):  # says when a second step of the project has to wait for the first
        async def acquire(self):
            if self.locked():
                waiting.set()
            return await super().acquire()

    mgr.auth_check, mgr.adapter.check = True, held
    f.c.app.state.flow.step_locks["demo"] = StepLock()
    first = threading.Thread(target=lambda: out.append(f.post("/design/start").status_code))
    second = threading.Thread(target=lambda: again.append(f.post("/design/start")))
    first.start()
    try:
        assert reached.wait(WAIT_S)
        second.start()
        f.until(lambda: waiting.is_set() or again, "the second start is refused or waits")
    finally:
        release.set()
        first.join(WAIT_S)
    second.join(WAIT_S)
    assert out == [201]
    assert again[0].status_code == 409 and again[0].json()["error"]["code"] == "DESIGN_STARTED", again[0].text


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


def test_start_is_refused_on_a_finished_version(flow, monkeypatch):
    monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", True)
    f = flow
    autonomous(f)
    start(f)
    f.until(lambda: markers(f), "marked")
    turn_over(f, "stopped")  # by moshpit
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


@pytest.mark.parametrize("busy", ["in a turn", "waiting for the PO", "queued", "rate limit pause", "open ask"])
def test_switching_while_the_designer_works_marks_nothing(flow, busy):
    f = flow
    release = threading.Event()

    async def works(client, text, tools):
        await draws(client, text, tools)
        if busy == "in a turn":
            await hold_open(release)
        elif busy == "waiting for the PO":
            await tools.ask_po("Which colour?", "c", ["red", "blue"], "red", True, "legal",
                               why="The colour decides the label.",
                               option_effects=["red: ship the red label.", "blue: ship the blue label."])
        elif busy == "open ask":
            await tools.ask("Which grid?", ["a", "b"], "a", "legal", why="The grid decides what gets built.",
                            option_effects=["a: build the a grid.", "b: build the b grid."])

    f.script.on["designer"] = works
    if busy == "rate limit pause":
        script = f.sdk.behavior

        async def limited(client, text):
            async for m in script(client, text):
                if type(m).__name__ == "ResultMessage":
                    yield rate_limit_msg(status="rejected")
                yield m

        f.sdk.behavior = limited
    elif busy == "open ask":
        f.c.app.state.runs.ask_wait_s = 0.01
    run = start(f)
    f.until(lambda: f.sql("SELECT 1 FROM audit_event WHERE action = 'wrote mockup'"), "screen")
    if busy == "waiting for the PO":
        turn_over(f, "paused")
    elif busy in ("rate limit pause", "open ask"):
        turn_ended(f, run)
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
