"""A crew question is closed by an answer or a rejection, never by a bare approval: the asker would get nothing."""
from functools import partial

import pytest

from moshpit.gates.errors import GateError
from tests.raised_gates import open_gate
from tests.test_control_mcp import Mcp

SHAPES = {"one-question": {"question": "Which database should we use?", "kind": "how"},
          "question-list": {"questions": [{"text": "Which database should we use?"}], "kind": "how"}}
LEAD_TEXT = "This is a question. Answer it with moshpit_answer."


@pytest.fixture
def flow_api(build_api):
    client, f = build_api(auto_review=False)
    with client:
        yield f


def ask(f, payload, mode="lead") -> str:
    aid = open_gate(f.c.app, "stuck", "Question: ask", payload=payload)["id"]
    with f.c.app.state.flow.conn() as c:  # the lead decides only what the rules give to it
        c.execute("UPDATE approval SET mode = ? WHERE id = ?", (mode, aid))
        c.commit()
    return aid


def approval(f, aid) -> dict:
    return f.get(f"/approvals/{aid}").json()


def lead_decides(f, aid, outcome):
    return f.c.portal.call(partial(f.c.app.state.gate_client.decide, aid, outcome, "fine", "A-01", project_id="demo"))


def person_approves(f, aid):
    r = f.decide(aid, "approve")
    return r.status_code, r.json()["error"]["code"]


def mcp_approves(f, aid):
    f.ok(f.c.put(f.p + "/mcp-can-decide", json={"mcp_can_decide": True}))
    return Mcp(f).call("decide", project_id="demo", approval_id=aid, outcome="approve", reason="fine")


@pytest.mark.parametrize("payload", SHAPES.values(), ids=SHAPES.keys())
def test_the_lead_cannot_approve_a_crew_question(flow_api, payload):
    aid = ask(flow_api, payload)
    with pytest.raises(GateError) as e:
        lead_decides(flow_api, aid, "approve")
    assert (e.value.code, e.value.message) == ("ANSWER_OR_REJECT", LEAD_TEXT)
    assert approval(flow_api, aid)["status"] == "open"


@pytest.mark.parametrize("payload", SHAPES.values(), ids=SHAPES.keys())
def test_a_person_cannot_approve_a_crew_question(flow_api, payload):
    aid = ask(flow_api, payload, mode="human")
    assert person_approves(flow_api, aid) == (422, "ANSWER_OR_REJECT")
    assert approval(flow_api, aid)["status"] == "open"


@pytest.mark.parametrize("payload", SHAPES.values(), ids=SHAPES.keys())
def test_an_outside_agent_cannot_approve_a_crew_question(flow_api, payload):
    aid = ask(flow_api, payload)
    failed, said = mcp_approves(flow_api, aid)
    assert failed and "answer it or reject it" in said
    assert approval(flow_api, aid)["status"] == "open"


def test_the_lead_still_rejects_a_question_and_approves_a_stuck_agent(flow_api):
    question, gave_up = ask(flow_api, SHAPES["one-question"]), ask(flow_api, {})
    assert lead_decides(flow_api, question, "reject")["status"] == "rejected"
    assert lead_decides(flow_api, gave_up, "approve")["status"] == "approved"


def test_a_lead_that_may_not_decide_a_question_is_not_told_to_answer_it(flow_api):
    aid = ask(flow_api, {"question": "May I publish it?", "kind": "outward"}, mode="human")
    with pytest.raises(GateError) as e:
        lead_decides(flow_api, aid, "approve")
    assert e.value.code == "HUMAN_ONLY"
