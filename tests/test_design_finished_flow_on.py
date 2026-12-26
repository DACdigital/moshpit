"""What keeps a design version from being finished or approved holds with the autonomous flow on too: moshpit then
stops the designer's run after each turn, asks the architect, raises the gate and tries again by itself."""

import threading

import pytest

from moshpit.flow import autopilot, design
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from tests.test_approvals import LEAD
from tests.test_design_finished import autonomous, draws, flow, markers, start, turn_over  # noqa: F401
from tests.waiting import hold_open, until


def held_designer(f, turns):
    """The designer draws and holds each turn until the test releases it."""
    release, held = [threading.Event() for _ in range(turns)], []

    async def slow(client, text, tools):
        await draws(client, text, tools)
        held.append(text)
        await hold_open(release[len(held) - 1])

    f.script.on["designer"] = slow
    return release, held


def design_gates(f):
    return f.sql("SELECT id, status FROM approval WHERE project_id = 'demo' AND gate = 'phase' AND"
                 " json_extract(payload, '$.phase_id') = 'design'")


@pytest.mark.parametrize("cut", ["interrupt", "redirect"])
def test_with_the_flow_on_a_cut_turn_marks_nothing_and_the_next_one_does(flow, cut):
    f = flow
    autonomous(f)
    release, held = held_designer(f, 2)
    run = start(f)
    f.until(lambda: held, "turn held")
    f.ok(f.post(f"/runs/{run}/{cut}", {"text": "stop that"} if cut == "redirect" else None), 202)
    release[0].set()  # the cut turn ends now
    if cut == "interrupt":
        turn_over(f)  # moshpit does not stop a run whose turn a person cut
        assert markers(f) == []
        f.ok(f.post(f"/runs/{run}/messages", {"text": "go on"}), 202)
    f.until(lambda: len(held) == 2, "the next turn runs")
    assert markers(f) == []
    release[1].set()
    f.until(lambda: markers(f), "the next turn marks it")
    assert markers(f) == [("v1", run)]
    turn_over(f, "stopped")  # that turn ended on its own: moshpit stops the run


def test_with_the_flow_on_a_second_turn_does_not_mark_the_version_again(flow):
    f = flow
    autonomous(f)
    release, held = held_designer(f, 2)
    run = start(f)
    f.until(lambda: held, "turn held")
    f.ok(f.post(f"/runs/{run}/messages", {"text": "bigger"}), 202)  # waits for this turn to end
    release[0].set()
    f.until(lambda: len(held) == 2, "second turn")
    release[1].set()
    turn_over(f, "stopped")  # by moshpit
    assert markers(f) == [("v1", run)]


def test_with_the_flow_on_an_interrupt_between_turns_does_not_void_the_next_one(flow):
    f = flow
    autonomous(f)
    release, held = held_designer(f, 2)
    run = start(f)
    f.until(lambda: held, "turn held")
    f.ok(f.post(f"/runs/{run}/interrupt"), 202)  # the only way a run is between turns: a person cut one
    release[0].set()
    turn_over(f)
    f.ok(f.post(f"/runs/{run}/interrupt"), 202)  # between turns: nothing to cut
    f.ok(f.post(f"/runs/{run}/messages", {"text": "go on"}), 202)
    f.until(lambda: len(held) == 2, "the next turn runs")
    release[1].set()
    turn_over(f, "stopped")
    assert markers(f) == [("v1", run)]


@pytest.mark.parametrize("who", ["the person", "the lead"])
def test_with_the_flow_on_a_version_emptied_after_its_gate_was_raised_is_not_approved(flow, who):
    f = flow

    async def silent(client, text, tools):
        pass

    f.script.on["lead"] = silent  # it decides nothing: the test does
    autonomous(f)
    start(f)
    [gate] = f.until(lambda: design_gates(f), "moshpit raises the design gate")
    repo = f.sql("SELECT repo_path FROM project")[0]["repo_path"]
    (design.vdir(repo, 1) / "screens.yaml").write_text("screens: []\n")
    by = {"decider_kind": "human", "decider_id": "human"} if who == "the person" else {
        "decider_kind": "lead", "decider_id": LEAD}
    with f.c.app.state.flow.conn() as c:
        with pytest.raises(GateError) as refused:
            approvals.decide(c, f.c.app.state.bus, "demo", gate["id"], "approve", note="fine", **by)
        c.rollback()
    assert refused.value.code == "NO_DESIGN"
    assert design_gates(f)[0]["status"] == "open"
    assert f.sql("SELECT current_phase FROM project")[0]["current_phase"] == "design"


def test_with_the_flow_on_a_designer_that_saves_no_screen_is_tried_again_and_never_finishes(flow):
    f = flow

    async def blocked(client, text, tools):
        await tools.done("Blocked: no screens saved", [])

    f.script.on["designer"] = blocked
    autonomous(f)
    start(f)
    mgr = f.c.app.state.runs

    def stopped_trying():
        with f.c.app.state.flow.conn() as c:
            return autopilot.gave_up(c, "demo", "design")

    until(stopped_trying, "moshpit did not give up", wait_s=60)
    f.until(lambda: not f.c.app.state.flow.background and not mgr.role_busy("demo", "designer", or_idle=True), "quiet")
    assert len([x for x in f.script.calls if x[0] == "designer"]) == autopilot.TRIES
    assert markers(f) == [] and design_gates(f) == []
    assert f.post("/design/approve").json()["error"]["code"] == "NO_DESIGN"
    f.script.on["designer"] = draws
    start(f)  # a person can still start it
    f.until(lambda: markers(f), "marked")
