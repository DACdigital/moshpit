"""A screen reloads on the "decided" event of an approval, and a waiting run goes on with it. So the event is sent
after what the decision does is done: the recorded decisions are there when it arrives."""
import asyncio

import pytest

from moshpit.flow import po
from tests.test_control_mcp import Mcp

QUESTIONS = [{"text": "Which database should we use?"}, {"text": "Which port does it listen on?"}]
ANSWERS = {"Which database should we use?": "SQLite", "Which port does it listen on?": "9090"}


@pytest.fixture
def flow_api(build_api):
    client, f = build_api(auto_review=False)
    with client:
        yield f


def decisions_at_the_event(f, monkeypatch) -> list[list[str]]:
    """One entry per "decided" event: the recorded decisions of that approval at the moment it is published."""
    bus, seen = f.c.app.state.bus, []
    real = bus.publish

    def publish(event):
        if event.get("kind") == "approval" and event.get("event") == "decided":
            seen.append([d["answer"] for d in po.list_decisions(f.repo) if d["approval_id"] == event["approval_id"]])
        real(event)

    monkeypatch.setattr(bus, "publish", publish)
    return seen


def ask(f, payload=None) -> str:
    r = f.post("/approvals", {"gate": "stuck", "title": "Question: ask", "payload": payload or {"questions": QUESTIONS, "kind": "how"}})
    return f.ok(r, 201)["id"]


def by_human(f, aid):
    f.ok(f.decide(aid, "answer", answer=ANSWERS))


def by_mcp(f, aid):
    f.ok(f.c.put(f.p + "/mcp-can-decide", json={"mcp_can_decide": True}))
    Mcp(f).ok("decide", project_id="demo", approval_id=aid, outcome="answer", answer=ANSWERS, reason="known")


def by_lead(f, aid):
    with f.c.app.state.flow.conn() as c:  # the lead answers only what the rules give to it
        c.execute("UPDATE approval SET mode = 'lead' WHERE id = ?", (aid,))
        c.commit()
    asyncio.run(f.c.app.state.gate_client.answer(aid, ANSWERS, "known", "A-01", project_id="demo"))


@pytest.mark.parametrize("decide", [by_human, by_mcp, by_lead])
def test_every_decision_is_recorded_when_the_decided_event_is_sent(flow_api, monkeypatch, decide):
    aid = ask(flow_api)
    seen = decisions_at_the_event(flow_api, monkeypatch)
    decide(flow_api, aid)
    assert [sorted(s) for s in seen] == [["9090", "SQLite"]]


def test_a_remembered_approval_is_recorded_when_the_decided_event_is_sent(flow_api, monkeypatch):
    f = flow_api
    aid = f.ok(f.post("/approvals", {"gate": "spec", "title": "A spec", "action": "x"}), 201)["id"]
    seen = decisions_at_the_event(f, monkeypatch)
    out = f.ok(f.decide(aid, "approve", note="fine", covers="spec T-1"))
    assert out["effects"]["decision"]["covers"]
    assert [len(s) for s in seen] == [1]


def test_the_decided_event_is_sent_also_when_an_effect_fails(flow_api, monkeypatch):
    f = flow_api
    aid = ask(f)
    seen = decisions_at_the_event(f, monkeypatch)

    def boom(c, a):
        raise RuntimeError("no disk")

    monkeypatch.setattr(f.c.app.state.flow, "after_decision", boom)
    with pytest.raises(RuntimeError):
        f.decide(aid, "answer", answer=ANSWERS)
    assert seen == [[]]


def test_a_gate_is_decided_also_without_the_flow(flow_api, monkeypatch):
    f = flow_api
    aid = ask(f)
    seen = decisions_at_the_event(f, monkeypatch)
    monkeypatch.setattr(f.c.app.state, "flow", None)  # the gate routes can be installed with no flow
    out = f.ok(f.decide(aid, "answer", answer=ANSWERS))
    assert out["status"] == "answered" and "effects" not in out and seen == [[]]
