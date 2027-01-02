"""The plain fields of an approval the lead passes on that is not a question: they are stored, a spec approval also
says which option approves the text as it stands, and an approval passed on without them is stored as before."""

import pytest

from moshpit.gates import approvals, autonomy
from tests.test_question_plain import autonomous, crew_question, engine, lead_escalates  # noqa: F401  (fixture)

AS_IS = "Add the command as proposed"
OTHER = "Mark with a ! instead of a *"
REC = AS_IS
FIELDS = {"question": "Should the list get an important mark?", "why": "Every user of list sees it.",
          "options": [AS_IS, OTHER],
          "option_effects": ["The crew builds the plan.", "The planner writes the plan again."]}
SPEC = {"item_id": "R-9", "spec_path": ".moshpit/specs/R-9.md"}


def approval(env, gate, payload):
    autonomous(env.conn, "demo")
    env.conn.execute("UPDATE gate_rule SET mode = 'lead' WHERE project_id = 'demo'")
    env.conn.commit()
    return crew_question(env.conn, "demo", gate=gate, payload=payload)


def row(env, a):
    return approvals.get(env.conn, "demo", a["id"])


def test_a_spec_approval_keeps_the_plain_fields_and_the_option_that_approves(engine):  # noqa: F811
    a = approval(engine, "spec", SPEC)
    said = lead_escalates(engine, a["id"], REC, **FIELDS, as_proposed=AS_IS)
    assert "is_error" not in said
    got = row(engine, a)
    assert got["mode"] == "human" and got["escalated"] == 1
    assert got["payload"]["plain"] == {**FIELDS, "recommendation": REC, "as_proposed": AS_IS}
    assert got["payload"]["item_id"] == "R-9"


def test_the_option_that_approves_is_not_taken_from_the_recommendation(engine):  # noqa: F811
    a = approval(engine, "spec", SPEC)
    lead_escalates(engine, a["id"], OTHER, **FIELDS, as_proposed=AS_IS)
    plain = row(engine, a)["payload"]["plain"]
    assert plain["recommendation"] == OTHER and plain["as_proposed"] == AS_IS


@pytest.mark.parametrize("extra, expected", [({}, "as_proposed is missing"),
                                             ({"as_proposed": "yes"}, "as_proposed is not one of the options"),
                                             ({"as_proposed": 1}, "as_proposed is not one of the options")])
def test_a_spec_approval_with_options_and_no_approving_one_stays_with_the_lead(engine, extra, expected):  # noqa: F811
    a = approval(engine, "spec", SPEC)
    said = lead_escalates(engine, a["id"], REC, **FIELDS, **extra)
    assert expected in said["content"][0]["text"]
    got = row(engine, a)
    assert got["mode"] == "lead" and got["escalated"] == 0 and "plain" not in got["payload"]


def test_a_merge_approval_keeps_the_text_and_no_approving_option(engine):  # noqa: F811
    a = approval(engine, "merge", {"branch": "task/t"})
    lead_escalates(engine, a["id"], REC, **FIELDS, as_proposed=AS_IS)
    assert row(engine, a)["payload"]["plain"] == {**FIELDS, "recommendation": REC}


def test_half_the_plain_fields_are_refused(engine):  # noqa: F811
    a = approval(engine, "merge", {"branch": "task/t"})
    said = lead_escalates(engine, a["id"], REC, question=FIELDS["question"])
    assert "why is missing" in said["content"][0]["text"]
    assert row(engine, a)["mode"] == "lead"


@pytest.mark.parametrize("gate", ["spec", "merge"])
def test_an_approval_passed_on_without_plain_fields_is_as_before(engine, gate):  # noqa: F811
    a = approval(engine, gate, SPEC)
    lead_escalates(engine, a["id"], "Please look at it.")
    got = row(engine, a)
    assert got["mode"] == "human" and "plain" not in got["payload"] and got["decision_note"] == "Please look at it."


@pytest.mark.parametrize("options", [["Keep it", "Keep it"], ["Keep it", "Keep  it"], ["Keep it", "keep it"],
                                     ["Keep it", "Keep\u200b it"], ["Keep it", "Keep it (recommended)"]],
                         ids=["same", "inner-space", "case", "zero-width", "typed-mark"])
def test_two_options_that_read_the_same_are_refused(engine, options):  # noqa: F811
    a = approval(engine, "spec", SPEC)
    fields = FIELDS | {"options": options}
    said = lead_escalates(engine, a["id"], "Keep it", **fields, as_proposed="Keep it")
    assert "options has the same entry twice" in said["content"][0]["text"]
    assert row(engine, a)["mode"] == "lead"


def test_an_approval_moved_back_to_the_lead_loses_the_options_written_before(engine):  # noqa: F811
    a = approval(engine, "spec", SPEC)
    lead_escalates(engine, a["id"], REC, **FIELDS, as_proposed=AS_IS)
    assert "plain" in row(engine, a)["payload"]
    for mode in ("supervised", "autonomous"):
        autonomy.set_autonomy(engine.conn, engine.bus, "demo", mode, actor_id="po")
    moved = row(engine, a)
    assert moved["mode"] == "lead" and "plain" not in moved["payload"]
