"""Which words count as a quote, and what is kept of them."""

import json

import pytest

from tests.scenario_change_env import QUOTE, approval, order, problem, question, set_autonomy, signed
from tests.scenario_change_env import f  # noqa: F401 - the fixture
from tests.test_acceptance_earlier import two_items  # noqa: F401 - the fixture it needs


@pytest.mark.parametrize("answer,quote,counts", [
    ("Yes", "e", False),
    ("...", "  ", False),  # nothing quotes nothing
    ("Yes", "Yes", True),
    ("Yes, add must multiply now.", "add", False),
    ("Yes, add must multiply now.", "add must multiply", False),  # three words of five
    ("Yes, add must multiply now.", "add must multiply now", True),
    ("Yes, add must multiply now.", "Yes, add must multiply now", True),
    ("Multiply it.", "multiply it", False),  # capitals are the person's words
    ("Multiply it.", "Multiply it", True),
    ("the padd must multiply nowhere", "add must multiply now", False),  # whole words only
    ("it returns -1 for nobody", "it returns 1 for", False),
    ("Do not let it: add must multiply now is wrong", "add must", False),
])
def test_a_quote_is_the_whole_answer_or_at_least_four_of_its_words(f, answer, quote, counts):
    aid = question(f, answer)
    assert (problem(f, aid, quote=quote) is None) is counts


@pytest.mark.parametrize("source", ["question", "brief"])
def test_the_question_and_the_whole_answer_stay_with_the_order(f, source):
    whole = f"Sums no longer. {QUOTE}."
    if source == "brief":
        signed(f, whole)
        aid, question_text = "brief", "scope"
    else:
        aid, question_text = question(f, whole), "What must add do?"
    out = order(f, source=aid)  # supervised: a person is asked
    want = {"question": question_text, "said": whole}
    assert {k: approval(f, out["approval_id"])["payload"][k] for k in want} == want
    [row] = f.sql("SELECT question, said FROM scenario_change")
    assert dict(row) == want
    [entry] = f.sql("SELECT detail FROM audit_event WHERE action = 'ordered scenario change'")
    assert {k: json.loads(entry["detail"])[k] for k in want} == want


@pytest.mark.parametrize("make", [
    pytest.param(lambda f: None, id="no source"),
    pytest.param(lambda f: "AP-999", id="no such approval"),
    pytest.param(lambda f: question(f, by="lead"), id="answered by the lead"),
    pytest.param(lambda f: question(f, by="mcp"), id="answered over mcp"),
    pytest.param(lambda f: question(f, by="auto"), id="answered by a rule"),
    pytest.param(lambda f: question(f, outcome="reject"), id="not answered"),
    pytest.param(lambda f: question(f, "add stays as it is"), id="quote not in the answer"),
])
def test_without_a_persons_word_a_person_decides(f, make):
    source = make(f)
    set_autonomy(f, "autonomous")
    out = order(f, source=source)
    assert out["status"] == "proposed"
    gate = approval(f, out["approval_id"])
    assert gate["mode"] == "human" and gate["payload"]["source_problem"]
