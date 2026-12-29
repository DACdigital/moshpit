"""The signature of a milestone round: who may give it, what it writes, and what happens when it is not given."""

import pytest

from moshpit.flow import discovery
from moshpit.gates import approvals
from moshpit.gates.autonomy import set_autonomy
from moshpit.gates.errors import GateError
from tests.test_flow import build_flow  # noqa: F401
from tests.test_lead_proposals import PLAIN
from tests.test_rounds import ARCH_CHANGE, CHANGE, round_, rounds, started, to_architect, write  # noqa: F401
from tests.waiting import until

LEAD = "A-01"


def autonomous(f):
    with f.service.conn() as c:
        set_autonomy(c, f.service.bus, "demo", "autonomous", actor_id="alex")


def card(f, brief=None, arch=None, **over):
    """A round up to its signature; the open approval of it."""
    to_architect(f, **({} if brief is None else {"sections": brief}), **over)
    write(f, "architect", sections=arch or {})
    [a] = f.approvals("proposal")
    return a


def lead(f, aid, outcome="approve", **kw):
    return f.c.portal.call(lambda: f.c.app.state.gate_client.decide(aid, outcome, "small", LEAD, project_id="demo", **kw))


def texts(f) -> dict:
    return {k: v for d in discovery.DOCS for k, v in discovery.read_sections(f.repo, d).items()}


def status(f):
    return rounds(f)[-1]["status"]


def test_the_card_shows_the_old_and_the_new_text_of_each_changed_section(round_):
    f = round_
    a = card(f, arch=ARCH_CHANGE["sections"])
    shown = a["payload"]["changes"]
    for part in ("A CSV download.", "Phase 1: add(a, b) only.", "Phase 2: CSV export.", "ADR-01: pure function.",
                 "ADR-02", "Changes who may see or change data: no"):
        assert part in shown, part
    assert (a["mode"], a["status"]) == ("human", "open")


@pytest.mark.parametrize("section", ["goal", "metric", "owner", "users", "out_of_scope", "costs"])
def test_a_change_of_a_protected_section_is_a_persons(round_, section):
    f = round_
    autonomous(f)
    new = {section: "Something else entirely."}
    a = card(f, arch=new) if section == "costs" else card(f, brief=new)
    assert a["mode"] == "human"
    with pytest.raises(GateError) as e:
        lead(f, a["id"], inside_scope=True)
    assert e.value.code == "HUMAN_ONLY"


@pytest.mark.parametrize("over, mode", [
    ({"data_access": False}, "lead"), ({"data_access": True}, "human"), ({"data_access": None}, "human"),
    ({"sections": {"scope": "A paid export."}}, "human"), ({"delivers": "Export for $5."}, "human"),
], ids=["no", "yes", "not known", "money in a section", "money in what is delivered"])
def test_who_signs_a_small_round_of_an_autonomous_project(round_, over, mode):
    f = round_
    autonomous(f)
    assert card(f, **over)["mode"] == mode


def test_a_supervised_project_asks_the_person(round_):
    assert card(round_)["mode"] == "human"


def test_the_lead_signs_a_small_round_and_the_texts_are_written(round_):
    f = round_
    autonomous(f)
    a = card(f)
    assert "Scope" in a["payload"]["changes"]  # a word that sends another proposal to a person
    before = texts(f)
    lead(f, a["id"], inside_scope=True)
    until(lambda: status(f) == "plan", "signed")
    assert texts(f) == {**before, **CHANGE["sections"]}


def test_the_lead_says_outside_the_scope_and_the_person_decides(round_):
    f = round_
    autonomous(f)
    a = card(f)
    with pytest.raises(GateError) as e:
        lead(f, a["id"], inside_scope=False)
    assert e.value.code == "GOES_TO_A_PERSON"
    lead(f, a["id"], inside_scope=False, to_person=True)
    assert f.approvals("proposal")[0]["mode"] == "human"


def test_a_proposal_cannot_say_of_itself_that_it_signs_a_round(round_):
    f = round_
    autonomous(f)
    with f.service.conn() as c:
        a = approvals.raise_gate(c, f.service.bus, "demo", "proposal", "Change", role="advisor", payload={
            **PLAIN, "title": "Widen the scope", "milestone_round": {"number": 1, "lead_may": True}}).approval
    assert "milestone_round" not in a["payload"]
    with pytest.raises(GateError) as e:
        lead(f, a["id"], inside_scope=True)
    assert e.value.code == "GOES_TO_A_PERSON"


@pytest.mark.parametrize("screens, then", [(False, "plan"), (True, "design")])
def test_a_person_signs(round_, screens, then):
    f = round_
    a = card(f, screens_change=screens)
    f.ok(f.decide(a["id"]))
    until(lambda: status(f) == then, "signed")
    assert texts(f)["scope"] == CHANGE["sections"]["scope"]


def test_a_round_that_changes_no_section_is_signed_all_the_same(round_):
    f = round_
    before = texts(f)
    a = card(f, brief={})
    assert "No section" in a["payload"]["changes"]
    f.ok(f.decide(a["id"]))
    until(lambda: status(f) == "plan", "signed")
    assert texts(f) == before


def test_a_rejected_round_goes_back_to_the_analyst_with_the_note(round_):
    f = round_
    a = card(f)
    before = texts(f)
    f.ok(f.decide(a["id"], "reject", note="Only the names."))
    until(lambda: any("Only the names." in t for t in f.crew.told["analyst"]), "analyst told")
    assert status(f) == "questions" and texts(f) == before
    with pytest.raises(GateError) as e:  # the architect waits for the analyst's new proposal
        write(f, "architect", sections={})
    assert e.value.code == "NO_ROUND"
    write(f, "analyst", **{**CHANGE, "delivers": "Names only."})
    until(lambda: any("Names only." in t for t in f.crew.told["architect"]), "architect told")
    write(f, "architect", sections={})
    [again] = f.approvals("proposal")
    assert again["id"] != a["id"] and "Names only." in again["payload"]["changes"]


def test_a_withdrawn_round_is_dropped(round_):
    f = round_
    a = card(f)
    f.ok(f.decide(a["id"], "withdraw"))
    assert status(f) == "dropped"
    assert f.approvals("proposal") == []


def test_a_section_changed_before_the_signature_writes_nothing_and_goes_back(round_):
    f = round_
    a = card(f)
    f.ok(f.c.put(f.p + "/discovery/sections/scope", json={"text": "Changed by a person."}))
    f.ok(f.decide(a["id"]))
    until(lambda: status(f) == "questions", "sent back")
    assert texts(f)["scope"] == "Changed by a person."
    until(lambda: any("not written" in t for t in f.crew.told["analyst"]), "analyst told")


def test_the_lead_changes_nothing_for_a_signed_round(round_):
    f = round_
    a = card(f)
    f.ok(f.decide(a["id"]))
    until(lambda: status(f) == "plan", "signed")
    for call in (lambda: f.service.brief_amend("demo", LEAD, a["id"], "goal", "New goal."),
                 lambda: f.service.proposal_applied("demo", LEAD, a["id"], "done"),
                 lambda: f.service.replan("demo", LEAD, a["id"], "plan it")):
        with pytest.raises(GateError) as e:
            f.c.portal.call(call)
        assert e.value.code == "CARD", e.value.message
