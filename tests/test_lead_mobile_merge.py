"""A merge that went through the mobile check is the lead's in an autonomous project, never automatic and never an
outside agent's; a supervised project leaves it to a person, also one that was autonomous when the gate was raised."""

import functools

import pytest

from moshpit import db
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from tests.test_mobilecheck import CONFIG, fake, settings, to_review  # noqa: F401  (fake is a fixture)


@pytest.fixture
def build_flow(build_api):
    client, f = build_api()
    with client:
        yield f


def _sql(f, query: str) -> None:
    with db.connect(f.c.app.state.db_path) as c:
        c.execute(query)
        c.commit()


def _autonomy(f, autonomy: str) -> None:
    f.ok(f.c.put(f.p + "/autonomy", json={"autonomy": autonomy}))


def _gate(f, autonomy: str, rule: str | None = None) -> tuple[str, dict]:
    settings(f, **CONFIG)
    _autonomy(f, autonomy)
    tid = to_review(f, "frontend-dev")
    if rule:
        _sql(f, "DELETE FROM gate_rule WHERE project_id = 'demo' AND gate = 'merge'")
        _sql(f, "INSERT INTO gate_rule (project_id, uid, gate, mode, level, created_at)"
                f" VALUES ('demo', 'R-M', 'merge', '{rule}', 4, '2026-01-01T00:00:00Z')")
    gate = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert gate["payload"]["mobile_checked"] is True
    return tid, gate


def _now(f, a: dict) -> dict:
    return next(g for g in f.approvals("merge") if g["id"] == a["id"])


def _lead_approves(f, a: dict) -> None:
    decide = functools.partial(f.c.app.state.gate_client.decide, a["id"], "approve", "fine", "A-01", project_id="demo")
    f.c.portal.call(decide)  # on the server's loop, as the lead's tool does: what follows runs there


@pytest.mark.parametrize("rule", [None, "auto", "lead", "human"])
def test_the_lead_merges_in_an_autonomous_project(build_flow, fake, rule):
    f = build_flow
    tid, a = _gate(f, "autonomous", rule)
    assert (a["mode"], a["status"]) == ("lead", "open"), a
    assert "Look at the pages yourself." in a["payload"]["note"]
    _lead_approves(f, a)
    f.wait_task(tid, "done")


@pytest.mark.parametrize("rule", [None, "auto", "lead"])
def test_a_person_merges_in_a_supervised_project(build_flow, fake, rule):
    f = build_flow
    _, a = _gate(f, "supervised", rule)
    assert (a["mode"], a["status"]) == ("human", "open"), a
    with pytest.raises(GateError):
        _lead_approves(f, a)
    assert _now(f, a)["status"] == "open"


@pytest.mark.parametrize("rule", [None, "lead"])
def test_an_open_gate_goes_back_to_a_person_and_to_the_lead_again(build_flow, fake, rule):
    f = build_flow
    _, a = _gate(f, "autonomous", rule)
    _autonomy(f, "supervised")
    assert _now(f, a)["mode"] == "human"
    _autonomy(f, "autonomous")
    assert _now(f, a)["mode"] == "lead"


def test_the_lead_is_refused_when_the_autonomy_changed_under_an_open_gate(build_flow, fake):
    f = build_flow
    _, a = _gate(f, "autonomous")
    _sql(f, "UPDATE project SET autonomy = 'supervised' WHERE id = 'demo'")  # not through the switch
    with pytest.raises(GateError) as refused:
        _lead_approves(f, a)
    assert refused.value.code == "HUMAN_ONLY"


def test_an_outside_agent_does_not_decide_it(build_flow, fake):
    f = build_flow
    _, a = _gate(f, "autonomous")
    with db.connect(f.c.app.state.db_path) as c, pytest.raises(GateError) as refused:
        approvals.decide(c, f.c.app.state.bus, "demo", a["id"], "approve", decider_kind="mcp", decider_id="x",
                         reason="fine")
    assert refused.value.code == "HUMAN_ONLY"


def test_a_gate_raised_again_for_it_is_the_leads_too(build_flow, fake):
    f = build_flow
    tid, a = _gate(f, "autonomous")
    _sql(f, "UPDATE task SET owns = '[\"other.py\"]' WHERE project_id = 'demo'")  # the gate now shows wrong files
    _lead_approves(f, a)
    new = f.until(lambda: [g for g in f.approvals("merge") if g["id"] != a["id"] and g["status"] == "open"],
                  "the gate raised again")[0]
    assert new["mode"] == "lead" and new["payload"]["lead_may"] is True
    assert "Look at the pages yourself." in new["payload"]["note"]
    _sql(f, "UPDATE project SET autonomy = 'supervised' WHERE id = 'demo'")  # as a sync of the project files does
    with pytest.raises(GateError) as refused:
        _lead_approves(f, new)
    assert refused.value.code == "HUMAN_ONLY"
