"""A design version without screens: the designer's run ended and saved nothing. The card offers a start, not nothing."""

import pytest

from tests.test_design_finished import autonomous, flow, start, turn_over  # noqa: F401  (flow is a fixture)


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
def test_a_done_run_that_saved_no_screen_leaves_a_start(flow, autonomy):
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
