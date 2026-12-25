"""Which crew questions an agent seat may decide, and which stay with the human (the owner-reserved kinds)."""
import dataclasses

import pytest

from moshpit.events import EventBus
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from moshpit.gates.routing import is_crew_question
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests.test_approvals import LEAD, DEV, set_rules

AGENT_KINDS = ("how", "what", "why")
RESERVED = ("outward", "budget_limits", "goal_change", "security_exception", "legal", "irreversible")
NOT_CLASSIFIED = "the agent did not say what kind of question this is"
QUESTION_GATES = ("stuck", "question")


@pytest.fixture
def pid(conn, repo):
    write_template(repo, "Demo", "demo")
    sync_project(conn, repo)
    return "demo"


def ask(conn, pid, gate, kind=..., **extra):
    """An agent raises a question. `kind=...` means the payload has no kind key at all."""
    payload = {"question": "Which index should the search use?", **extra}
    if kind is not ...:
        payload["kind"] = kind
    return approvals.raise_gate(conn, EventBus(), pid, gate, "Q", agent_id=DEV, payload=payload)


@pytest.mark.parametrize("gate", QUESTION_GATES)
@pytest.mark.parametrize("kind", AGENT_KINDS)
def test_how_what_why_go_to_the_lead_when_the_project_is_autonomous(conn, pid, gate, kind):
    set_rules(conn, pid, (gate, "human", None, None), autonomy="autonomous")
    res = ask(conn, pid, gate, kind)
    assert res.outcome == "pending" and res.approval["mode"] == "lead"
    done = approvals.decide(conn, EventBus(), pid, res.approval["id"], "answer", decider_kind="lead",
                            decider_id=LEAD, note="the plan says so", answer="Use the btree index.")
    assert done["status"] == "answered" and done["decider_kind"] == "lead"


@pytest.mark.parametrize("gate", QUESTION_GATES)
@pytest.mark.parametrize("kind", [*RESERVED, NOT_CLASSIFIED, "HOW", " how", "", None, 7, ["how"], {"how": 1}])
def test_an_owner_reserved_or_unclassified_question_stays_with_the_human(conn, pid, gate, kind):
    set_rules(conn, pid, (gate, "human", None, None), autonomy="autonomous")
    res = ask(conn, pid, gate, kind)
    assert res.outcome == "pending" and res.approval["mode"] == "human"
    for decider_kind, decider_id, extra in (("lead", LEAD, {}), ("mcp", "ext", {"reason": "r"})):
        with pytest.raises(GateError) as e:
            approvals.decide(conn, EventBus(), pid, res.approval["id"], "answer", decider_kind=decider_kind,
                             decider_id=decider_id, note="n", answer="yes", **extra)
        assert e.value.code == "HUMAN_ONLY"
    human = approvals.decide(conn, EventBus(), pid, res.approval["id"], "answer", decider_kind="human",
                             decider_id="alex", answer="yes")
    assert human["status"] == "answered"


@pytest.mark.parametrize("gate", QUESTION_GATES)
@pytest.mark.parametrize("autonomy", ["supervised", "autonomous"])
@pytest.mark.parametrize("rule_mode", ["auto", "lead", "human"])
def test_no_gate_rule_or_autonomy_mode_hands_a_security_exception_to_an_agent(conn, pid, gate, autonomy, rule_mode):
    set_rules(conn, pid, (gate, rule_mode, None, None), autonomy=autonomy)
    res = ask(conn, pid, gate, "security_exception")
    assert res.outcome == "pending" and res.approval["mode"] == "human" and res.approval["status"] == "open"


@pytest.mark.parametrize("kind", [*RESERVED, "nonsense", None])
def test_a_gate_rule_cannot_auto_approve_a_reserved_or_unclassified_question(conn, pid, kind):
    set_rules(conn, pid, ("question", "auto", None, None), autonomy="autonomous")
    res = ask(conn, pid, "question", kind)
    assert res.outcome == "pending" and res.approval["mode"] == "human"


def test_a_question_without_a_kind_key_goes_to_the_human(conn, pid):
    """Every question is classified when it is raised: no kind is "not classified", the human's."""
    set_rules(conn, pid, ("question", "human", None, None), autonomy="autonomous")
    a = ask(conn, pid, "question").approval
    assert a["mode"] == "human" and a["payload"]["kind"] is None


@pytest.mark.parametrize("gate", QUESTION_GATES)
@pytest.mark.parametrize("extra", [{}, {"blocking": True}], ids=["plain", "blocking"])
@pytest.mark.parametrize("kind", [*AGENT_KINDS, *RESERVED, NOT_CLASSIFIED, "HOW", "", None, 7, ["how"]])
def test_a_kind_alone_decides_who_may_decide_even_without_a_question_text(conn, pid, gate, extra, kind):
    """A gate raised with its caller's own payload can carry a kind and no question key."""
    set_rules(conn, pid, (gate, "lead", None, None), autonomy="supervised")
    agent_may = kind in AGENT_KINDS
    for decider_kind, decider_id, more in (("lead", LEAD, {}), ("mcp", "ext", {"reason": "r"})):
        res = approvals.raise_gate(conn, EventBus(), pid, gate, "Q", agent_id=DEV, payload={"kind": kind, **extra})
        assert res.approval["mode"] == ("lead" if agent_may else "human")
        decide = lambda: approvals.decide(conn, EventBus(), pid, res.approval["id"], "answer",  # noqa: E731
                                          decider_kind=decider_kind, decider_id=decider_id, note="n", answer="yes", **more)
        if agent_may:
            assert decide()["status"] == "answered"
        else:
            with pytest.raises(GateError) as e:
                decide()
            assert e.value.code == "HUMAN_ONLY"


def test_a_blocking_question_follows_its_kind(conn, pid):
    """Blocking means the asker waits, not that the human must answer."""
    set_rules(conn, pid, ("question", "human", None, None), autonomy="autonomous")
    assert ask(conn, pid, "question", "how", blocking=True).approval["mode"] == "lead"
    assert ask(conn, pid, "question", "legal", blocking=True).approval["mode"] == "human"
    assert ask(conn, pid, "question", None, blocking=True).approval["mode"] == "human"


def test_a_blocking_question_without_a_kind_key_still_goes_to_the_human(conn, pid):
    set_rules(conn, pid, ("question", "human", None, None), autonomy="autonomous")
    assert ask(conn, pid, "question", blocking=True).approval["mode"] == "human"


def test_a_stuck_gate_that_is_not_a_question_is_not_affected_by_a_kind(conn, pid):
    set_rules(conn, pid, ("stuck", "human", None, None), autonomy="autonomous")
    res = approvals.raise_gate(conn, EventBus(), pid, "stuck", "Needs a tool", agent_id=DEV, payload={"tool": "x"})
    assert res.approval["mode"] == "lead"


def test_the_policy_names_every_kind_once_and_cannot_be_changed():
    from moshpit.gates import routing

    assert routing.AGENT_KINDS == frozenset(AGENT_KINDS) and isinstance(routing.AGENT_KINDS, frozenset)
    assert routing.OWNER_RESERVED == frozenset(RESERVED) and isinstance(routing.OWNER_RESERVED, frozenset)
    assert not routing.AGENT_KINDS & routing.OWNER_RESERVED
    for name in ("AGENT_KINDS", "OWNER_RESERVED"):
        with pytest.raises(AttributeError):
            getattr(routing, name).add("x")  # type: ignore[attr-defined]
    assert dataclasses.is_dataclass(routing.Route) and routing.Route.__dataclass_params__.frozen


def test_every_kind_has_a_route_and_every_human_route_has_a_reason():
    from moshpit.gates import routing

    for kind in AGENT_KINDS:
        assert routing.classify(kind) == routing.Route(to_human=False, reason=None)
        assert routing.human_reason(kind) is None
    reasons = set()
    for kind in RESERVED:
        r = routing.classify(kind)
        assert r.to_human and r.reason and r.reason == routing.human_reason(kind) and r.reason != NOT_CLASSIFIED
        reasons.add(r.reason)
    assert len(reasons) == len(RESERVED)  # each reserved kind says its own reason
    for kind in ("", "HOW", "nonsense", None, 7, ["how"]):
        assert routing.classify(kind) == routing.Route(to_human=True, reason=NOT_CLASSIFIED)
        assert routing.human_reason(kind) == NOT_CLASSIFIED


@pytest.mark.parametrize("payload,asks", [
    ({"question": "Why?"}, True),
    ({"questions": [{"text": "Why?"}]}, True),
    ({}, False),
    ({"question": ""}, False),
    ({"questions": []}, False),
    ({"questions": "not a list"}, False),
    ({"questions": {"a": 1}}, False),
    ({"questions": 1}, False),
])
def test_a_stuck_gate_is_a_question_only_with_a_question_text_or_a_non_empty_list(payload, asks):
    assert is_crew_question("stuck", payload) is asks
