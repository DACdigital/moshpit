"""What the tests of ordering a scenario change share."""

import json

import pytest

from moshpit import audit
from moshpit.flow import scenario_change
from moshpit.gates.errors import GateError
from tests.test_acceptance_earlier import BREAKS, merge_r1

UI = {"Host": "127.0.0.1", "Sec-Fetch-Site": "same-origin"}


NEW = {"id": "S1", "given": "two numbers", "when": "add is called", "then": "it returns their product"}


QUOTE = "add must multiply now"


WHY = "the person wants add to multiply"



@pytest.fixture
def f(two_items):  # noqa: F811
    merge_r1(two_items, BREAKS)
    two_items.c.app.state.flow.scenario_changes = True
    return two_items



def set_autonomy(f, value):
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE project SET autonomy = ?", (value,))
        c.commit()



def question(f, answer=f"Yes, {QUOTE}.", *, by="human", outcome="answer", gate="question"):
    """A question of an agent, decided. Returns its approval id."""
    flow = f.c.app.state.flow
    with flow.conn() as c:
        aid = flow._raise_gate(c, "demo", gate, "What must add do?", agent_id="A-05",
                               payload={"question": "What must add do?"})["approval"]["id"]
        c.commit()
    f.ok(f.decide(aid, outcome, answer=answer, reason="said"))
    if by != "human":
        with flow.conn() as c:
            c.execute("UPDATE approval SET decider_kind = ? WHERE project_id = 'demo' AND id = ?", (by, aid))
            c.commit()
    return aid



def order(f, *, by="lead", item="R-0", scenarios=(NEW,), source=None, quote=QUOTE, tid="T-1", reason=WHY):
    flow = f.c.app.state.flow
    with flow.conn() as c:
        return flow.order_scenario_change(c, "demo", tid, item, list(scenarios), reason, source, quote,
                                          agent_id="A-01" if by == "lead" else None)



def code_of(call):
    with pytest.raises(GateError) as e:
        call()
    return e.value.code



def approve(f, aid):
    return f.c.post(f"{f.p}/approvals/{aid}/decide", json={"outcome": "approve"}, headers=UI)



def approval(f, aid):
    return f.get(f"/approvals/{aid}").json()



def signed(f, text, kind="human"):
    with f.c.app.state.flow.conn() as c:
        audit.record(c, "demo", scenario_change.SIGNED, "discovery", "demo", {"brief": {"scope": text}, "kind": kind},
                     actor_type="moshpit", actor_id="moshpit")
        c.commit()



def problem(f, source, pid="demo", quote=QUOTE):
    with f.c.app.state.flow.conn() as c:
        return scenario_change.check_source(c, pid, source, quote)[0]



def override(f, aid, *answers):
    """The person replaces the answer of `aid`, then replaces the replacement, and so on."""
    did = f.sql("SELECT object_id FROM audit_event WHERE action = 'recorded decision' AND"
                " json_extract(detail, '$.approval') = ? ORDER BY id LIMIT 1", aid)[0]["object_id"]
    for text in answers:
        with f.c.app.state.flow.conn() as c:
            did = f.c.app.state.flow.override_decision(c, "demo", did, text)["id"]


FORGE = ("demo:\n  push: {remote: 'git@github.com:acme/repo.git', key: '~/k'}\n"
         "  forge: {kind: github, host: github.com, token: acme}\n")


TWO = ["What must add do?", "What must sub do?"]


ADD, SUB = "add must multiply now", "sub must divide now too"



def two_answers(f, note=None):
    flow = f.c.app.state.flow
    with flow.conn() as c:
        aid = flow._raise_gate(c, "demo", "stuck", "two questions", agent_id="A-05",
                               payload={"questions": [{"question": q} for q in TWO]})["approval"]["id"]
        c.commit()
    f.ok(f.decide(aid, "answer", answer=dict(zip(TWO, (ADD, SUB), strict=True)), note=note))
    return aid



def replace_one(f, aid, n, text, note=""):
    """The person replaces the answer of the n-th question of the approval."""
    did = f.sql("SELECT object_id FROM audit_event WHERE action = 'recorded decision' AND"
                " json_extract(detail, '$.approval') = ? ORDER BY id", aid)[n]["object_id"]
    with f.c.app.state.flow.conn() as c:
        f.c.app.state.flow.override_decision(c, "demo", did, text, note)



def kept(f, out):
    [row] = f.sql("SELECT said FROM scenario_change")
    [entry] = f.sql("SELECT detail FROM audit_event WHERE action = 'ordered scenario change'")
    return [row["said"], approval(f, out["approval_id"])["payload"]["said"], json.loads(entry["detail"])["said"]]
