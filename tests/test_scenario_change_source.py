"""What counts as a person's word: answers, replaced answers, notes and the signed brief."""

import pytest

from moshpit import audit
from moshpit.flow import discovery
from moshpit.gates import approvals
from tests.scenario_change_env import ADD, QUOTE, SUB, TWO, approval, kept, order, override, problem, question, replace_one, set_autonomy, signed, two_answers
from tests.scenario_change_env import f  # noqa: F401 - the fixture
from tests.test_acceptance_earlier import two_items  # noqa: F401 - the fixture it needs


def test_an_empty_quote_is_no_source(f):
    aid = question(f)
    set_autonomy(f, "autonomous")
    assert order(f, source=aid, quote="  ")["status"] == "proposed"


def test_an_answer_the_person_replaced_counts_with_its_new_text_only(f):
    aid = question(f)
    did = f.sql("SELECT object_id FROM audit_event WHERE action = 'recorded decision' AND"
                " json_extract(detail, '$.approval') = ?", aid)[0]["object_id"]
    with f.c.app.state.flow.conn() as c:
        f.c.app.state.flow.override_decision(c, "demo", did, "No: add keeps adding, but logs.")
    set_autonomy(f, "autonomous")
    assert order(f, source=aid)["status"] == "proposed"  # the old words
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE scenario_change SET status = 'rejected'")
        c.commit()
    assert order(f, source=aid, quote="add keeps adding, but logs")["status"] == "approved"


def test_the_brief_as_a_person_signed_it_is_a_source(f):
    signed(f, f"Sums. {QUOTE}.")
    set_autonomy(f, "autonomous")
    assert order(f, source="brief")["status"] == "approved"


def test_words_that_are_not_in_the_signed_brief_show_no_text_of_it(f):
    signed(f, "add must give the sum of the two numbers")
    out = order(f, source="brief")  # who decides reads why, never a whole document passed off as an answer
    assert (out["status"], out["question"], out["said"]) == ("proposed", None, None)
    assert out["source_problem"] == "the quoted words are not in brief"


@pytest.mark.parametrize("make", [
    pytest.param(lambda f: None, id="no record of what was signed"),
    pytest.param(lambda f: signed(f, f"Sums. {QUOTE}.", "lead"), id="signed by the lead"),
    pytest.param(lambda f: signed(f, "Sums."), id="not in the signed text"),
])
def test_a_brief_nobody_signed_so_is_no_source(f, make):
    make(f)
    with f.c.app.state.flow.conn() as c:  # amended later: the words are in the brief now
        project = f.c.app.state.flow.project(c, "demo")
    path = discovery.ddir(project["repo_path"]) / "brief.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"## Scope\n{QUOTE}\n")
    set_autonomy(f, "autonomous")
    assert order(f, source="brief")["status"] == "proposed"


def test_a_project_with_no_record_of_its_signature_has_no_brief_as_a_source(f):
    assert problem(f, "brief", pid="signed-before-this") == "there is no record of the brief as it was signed"


def test_an_approval_that_is_no_question_is_no_source(f):
    gate = f.sql("SELECT id FROM approval WHERE gate = 'spec' LIMIT 1")[0]["id"]
    assert problem(f, gate) == f"{gate} is not a question"


def test_a_replaced_answer_whose_new_words_were_not_kept_is_no_source(f):
    aid = question(f)
    with f.c.app.state.flow.conn() as c:  # an override made before the words were kept
        did = c.execute("SELECT object_id FROM audit_event WHERE action = 'recorded decision' AND"
                        " json_extract(detail, '$.approval') = ?", (aid,)).fetchone()["object_id"]
        audit.record(c, "demo", "overrode decision", "decision", did, {"new": "D-99", "note": ""})
        c.commit()
    assert "not kept" in problem(f, aid)


def test_only_the_last_of_several_replaced_answers_counts(f):
    aid = question(f, "no")
    override(f, aid, "Yes, add must multiply now.", "No, add stays as it is.")
    assert problem(f, aid) == f"the quoted words are not in {aid}"
    assert problem(f, aid, quote="No, add stays as it is.") is None


@pytest.mark.parametrize("n", [0, 1])
def test_a_replaced_answer_of_one_of_several_questions_stops_counting(f, n):
    aid = two_answers(f)
    new = "No, that stays as it is."
    replace_one(f, aid, n, new)
    old, untouched = (ADD, SUB)[n], (ADD, SUB)[1 - n]
    assert problem(f, aid, quote=old) == f"the quoted words are not in {aid}"
    assert problem(f, aid, quote=new) is None
    assert problem(f, aid, quote=untouched) is None


@pytest.mark.parametrize("n", [0, 1])
def test_the_kept_question_is_the_one_that_was_answered(f, n):
    out = order(f, source=two_answers(f), quote=(ADD, SUB)[n])
    payload = approval(f, out["approval_id"])["payload"]
    assert (payload["question"], payload["said"]) == (TWO[n], (ADD, SUB)[n])


def test_the_note_on_an_answer_stays_with_the_order(f):
    out = order(f, source=two_answers(f, note="Only after I say so."), quote=ADD)
    assert kept(f, out) == [f"{ADD}\n(note: Only after I say so.)"] * 3


def test_the_notes_of_a_replaced_answer_stay_with_the_order_and_are_no_source(f):
    aid = two_answers(f, note="Only after I say so.")
    replace_one(f, aid, 0, "add must add from now", "Not before the release is out.")
    assert problem(f, aid, quote="Not before the release is out") == f"the quoted words are not in {aid}"
    out = order(f, source=aid, quote="add must add from now")
    want = ("add must add from now\n(note: Not before the release is out.)\n"
            "(note on the replaced answer: Only after I say so.)")
    assert kept(f, out) == [want] * 3


@pytest.mark.parametrize("questions", [1, 2])
def test_a_replaced_answer_from_before_the_question_was_kept(f, questions):
    flow = f.c.app.state.flow
    payload = {"question": TWO[0]} if questions == 1 else {"questions": [{"question": q} for q in TWO]}
    answer = ADD if questions == 1 else dict(zip(TWO, (ADD, SUB), strict=True))
    new = "No, that stays as it is."
    with flow.conn() as c:
        aid = flow._raise_gate(c, "demo", "stuck", "asked", agent_id="A-05", payload=payload)["approval"]["id"]
        c.commit()
        approvals.decide(c, flow.bus, "demo", aid, "answer", decider_kind="human", decider_id="po", answer=answer)
        # as an older moshpit wrote them: the record of the decision names no question
        audit.record(c, "demo", "recorded decision", "decision", "D-50", {"approval": aid})
        audit.record(c, "demo", "overrode decision", "decision", "D-50", {"new": "D-51", "note": "", "answer": new})
        c.commit()
    why = problem(f, aid, quote=new)
    assert why is None if questions == 1 else "which question" in why
