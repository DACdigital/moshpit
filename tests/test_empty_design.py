"""A design version without screens: the designer's run ended and saved nothing. The card offers a start, not nothing."""

import threading

import pytest

from moshpit.flow import design
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from tests.fakes import rate_limit_msg
from tests.test_approvals import LEAD
from tests.test_design_finished import autonomous, draws, flow, markers, start, stop, turn_ended, turn_over  # noqa: F401  (flow is a fixture)
from tests.waiting import hold_open


def next_action(f):
    return f.get("/next").json()


def blocked_run(f):
    async def blocked(client, text, tools):
        await tools.done("Blocked: no screens saved", [])

    f.script.on["designer"] = blocked
    start(f)
    f.until(lambda: f.sql("SELECT 1 FROM run WHERE ended_at IS NOT NULL AND agent_id = (SELECT id FROM agent WHERE"
                          " role_id = 'designer')"), "run over")


@pytest.mark.parametrize("autonomy", ["supervised", "autonomous"])
def test_a_done_run_that_saved_no_screen_leaves_a_start(flow, autonomy, monkeypatch):
    monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", False)  # with it on, moshpit starts the designer again itself
    f = flow
    if autonomy == "autonomous":
        autonomous(f)
    blocked_run(f)
    out = next_action(f)
    assert (out["action"]["kind"], out["action"]["detail"]) == ("start_design", "The designer's last run saved no screen.")
    design = next(p for p in out["phases"] if p["id"] == "design")
    assert design["progress"] == {"done": 0, "total": 1, "label": "no screens in the design yet"}
    assert f.post("/design/approve").json()["error"]["code"] == "NO_DESIGN"
    f.script.on["designer"] = lambda client, text, tools: tools.design_write("home", "<html><body>x</body></html>", "Home")
    start(f)


def test_an_idle_designer_that_saved_no_screen_is_pointed_at(flow):
    f = flow

    async def quiet(client, text, tools):
        pass

    f.script.on["designer"] = quiet
    start(f)
    turn_over(f)
    out = next_action(f)["action"]
    assert (out["kind"], out["title"]) == ("idle", "The designer saved no screen")


def saves_nothing(f, how):
    """A designer run that saved no screen and is still there."""
    release = threading.Event()

    async def works(client, text, tools):
        if how == "in a turn":
            await hold_open(release)
        elif how == "open ask":
            await tools.ask("Which grid?", ["a", "b"], "a", "how", why="The grid decides what gets built.",
                            option_effects=["a: build the a grid.", "b: build the b grid."])

    f.script.on["designer"] = works
    if how == "rate limit pause":
        script = f.sdk.behavior

        async def limited(client, text):
            async for m in script(client, text):
                if type(m).__name__ == "ResultMessage":
                    yield rate_limit_msg(status="rejected")
                yield m

        f.sdk.behavior = limited
    elif how == "open ask":
        f.c.app.state.runs.ask_wait_s = 0.01
    run = start(f)
    if how == "in a turn":
        f.until(lambda: any(c[0] == "designer" for c in f.script.calls), "asked")
    elif how == "idle":
        turn_over(f)
    else:
        turn_ended(f, run)
    return run, release


@pytest.mark.parametrize("how", ["in a turn", "rate limit pause", "open ask", "idle"])
def test_no_start_is_offered_while_a_designer_run_is_there(flow, how, monkeypatch):
    f = flow
    if how == "open ask":
        monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", True)
        autonomous(f)  # the question goes to the lead; a person's own would put its card first
    run, release = saves_nothing(f, how)
    try:
        why = f.get("/design").json()["start_refused"]
        refused = f.post("/design/start").json()["error"]
        assert (refused["code"], refused["message"]) == ("DESIGN_STARTED", why)
        assert "Runs" in why and "request-changes" not in why
        assert ("still open" if how == "idle" else "working or waiting") in why
        card = next_action(f)["action"]
        if how == "idle":
            assert card["title"] == "The designer saved no screen"
        elif how != "in a turn":
            title = "The lead is deciding" if how == "open ask" else "The designer is waiting"
            assert (card["kind"], card["title"]) == ("wait", title), card
    finally:
        release.set()
    stop(f, run)
    assert f.get("/design").json()["start_refused"] is None
    start(f)


@pytest.mark.parametrize("who", ["the person", "the lead"])
def test_a_version_emptied_after_its_gate_was_raised_is_not_approved(flow, who, monkeypatch):
    monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", False)  # with it on, moshpit stops the run and goes on itself
    f = flow
    autonomous(f)
    f.script.on["designer"] = draws
    run = start(f)
    f.until(lambda: markers(f), "marked")
    stop(f, run)
    aid = f.ok(f.post("/design/approve"), 201)["approval"]["id"]
    repo = f.sql("SELECT repo_path FROM project")[0]["repo_path"]
    (design.vdir(repo, 1) / "screens.yaml").write_text("screens: []\n")
    with f.c.app.state.flow.conn() as c:
        by = {"decider_kind": "human", "decider_id": "human"} if who == "the person" else {
            "decider_kind": "lead", "decider_id": LEAD}
        with pytest.raises(GateError) as refused:
            approvals.decide(c, f.c.app.state.bus, "demo", aid, "approve", note="fine", **by)
        assert refused.value.code == "NO_DESIGN"
        c.rollback()
        assert approvals.get(c, "demo", aid)["status"] == "open"
        why = f.get("/design").json()["start_refused"]  # what the person can really do, no disabled button
        assert "reject that approval" in why and "request-changes" not in why
        approvals.decide(c, f.c.app.state.bus, "demo", aid, "reject", note="nothing there", **by)
    assert f.sql("SELECT current_phase FROM project")[0]["current_phase"] == "design"
    assert f.get("/design").json()["start_refused"] is None  # marked finished, but with nothing left to keep
    f.script.on["designer"] = draws
    start(f)


def test_a_designer_run_without_a_version_does_not_claim_one(flow):
    f = flow
    agent = f.sql("SELECT id FROM agent WHERE project_id = 'demo' AND role_id = 'designer'")[0]["id"]
    release = threading.Event()

    async def looks(client, text, tools):
        await hold_open(release)

    f.script.on["designer"] = looks
    f.c.portal.call(f.c.app.state.runs.start_phase_run, "demo", agent, "look around")
    assert f.get("/design").json()["start_refused"] is None
    release.set()
