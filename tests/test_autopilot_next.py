"""After the lead rejects a design the designer starts the next version, and every start of it says what was asked."""

from moshpit.gates import approvals
from tests.test_approvals import LEAD
from tests.test_autopilot_advance import advance, auto, draws, failed_tries, flow, rows  # noqa: F401
from tests.test_autopilot_architect import architect_over, finish, state


def test_after_the_lead_rejects_the_designer_starts_the_next_version_with_the_note(auto):
    f = auto
    finish(f)
    f.ok(f.post("/design/comments", {"version": 1, "screen": "home", "x": 10, "y": 20, "text": "logo too small"}), 201)
    advance(f)
    architect_over(f)
    advance(f)
    with f.c.app.state.flow.conn() as c:
        aid = c.execute("SELECT id FROM approval WHERE project_id = 'demo' AND status = 'open'").fetchone()["id"]
        approvals.decide(c, f.c.app.state.bus, "demo", aid, "reject", decider_kind="lead", decider_id=LEAD,
                         note="tighten the spacing")
        c.commit()
    prompts = []

    async def again(client, text, tools):
        prompts.append(text)
        await draws(client, text, tools)

    f.script.on["designer"] = again
    advance(f)
    f.until(lambda: prompts and state(f) == "stopped", "second version drawn")
    assert f.sql("SELECT MAX(version) v FROM design_version")[0]["v"] == 2
    assert "tighten the spacing" in prompts[0] and "logo too small" in prompts[0]


def test_a_started_again_version_keeps_the_persons_change_note(auto):
    f = auto
    finish(f)
    prompts = []

    async def quiet(client, text, tools):
        prompts.append(text)

    f.script.on["designer"] = quiet
    f.ok(f.post("/design/request-changes", {"note": "use a darker header"}), 201)
    f.until(lambda: prompts, "asked")
    f.until(lambda: not f.c.app.state.runs.role_busy("demo", "designer", or_idle=True), "run over")
    advance(f)
    f.until(lambda: len(prompts) == 2, "started again")
    assert "use a darker header" in prompts[1]


def test_the_next_version_has_three_tries_of_its_own(auto):
    f = auto
    finish(f)
    advance(f)
    architect_over(f)
    advance(f)
    failed_tries(f, 3)
    with f.c.app.state.flow.conn() as c:
        aid = c.execute("SELECT id FROM approval WHERE project_id = 'demo' AND status = 'open'").fetchone()["id"]
        approvals.decide(c, f.c.app.state.bus, "demo", aid, "reject", decider_kind="lead", decider_id=LEAD, note="no")
        c.commit()
    advance(f)
    f.until(lambda: state(f) == "stopped" and f.sql("SELECT 1 FROM design_version WHERE version = 2"), "v2 drawn")
    assert rows(f, "autopilot gave up") == []


def reject_as_lead(f, note):
    with f.c.app.state.flow.conn() as c:
        aid = c.execute("SELECT id FROM approval WHERE project_id = 'demo' AND status = 'open'").fetchone()["id"]
        approvals.decide(c, f.c.app.state.bus, "demo", aid, "reject", decider_kind="lead", decider_id=LEAD, note=note)
        c.commit()


def test_a_try_of_the_old_version_does_not_count_for_the_next_one(auto):
    f = auto
    finish(f)
    advance(f)
    architect_over(f)
    advance(f)
    failed_tries(f, 2)
    reject_as_lead(f, "no")

    async def quiet(client, text, tools):
        pass

    f.script.on["designer"] = quiet
    advance(f)
    f.until(lambda: len(rows(f, "autopilot try failed")) == 3, "v2 saved nothing")
    f.until(lambda: not f.c.app.state.runs.role_busy("demo", "designer", or_idle=True), "run over")
    advance(f)
    f.until(lambda: len(rows(f, "autopilot try failed")) == 4, "tried again")
    assert rows(f, "autopilot gave up") == []


def test_after_two_rejects_of_the_lead_the_third_version_is_the_persons(auto):
    f = auto
    finish(f)

    def to_the_gate():
        advance(f)
        architect_over(f)
        advance(f)

    for round_, note in ((2, "tighten the spacing"), (3, "logo too small")):
        to_the_gate()
        reject_as_lead(f, note)
        advance(f)
        f.until(lambda: state(f) == "stopped" and f.sql("SELECT 1 FROM design_version WHERE version = ?", round_),
                "next version drawn")
    to_the_gate()
    gate = f.sql("SELECT mode, payload FROM approval WHERE project_id = 'demo' AND status = 'open'")[0]
    assert gate["mode"] == "human" and "logo too small" in gate["payload"]
    card = f.get("/next").json()["action"]
    assert card["kind"] == "sign"
    assert card["detail"].endswith("is waiting for your decision: the lead rejected the design 2 times.")
    advance(f)
    assert f.sql("SELECT MAX(version) v FROM design_version")[0]["v"] == 3 and rows(f, "autopilot gave up") == []
