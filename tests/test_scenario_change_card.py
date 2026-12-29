"""A merge that carries a wanted change is a person's, or the lead's in an autonomous project: never a rule's. Its card
shows what changes."""

import pytest

from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from tests.scenario_change_env import NEW, QUOTE, WHY
from tests.scenario_change_env import f  # noqa: F401 - the fixture
from tests.test_acceptance_earlier import two_items  # noqa: F401 - the fixture it needs
from tests.test_approvals import set_rules
from tests.test_scenario_change_merge import FOLDER, NEW_TESTS, change, request, writes


def gate_of_a_change(f, *rules, autonomy="supervised"):
    writes(f, {f"{FOLDER}/test_add.py": NEW_TESTS})
    change(f)
    with f.c.app.state.flow.conn() as c:
        set_rules(c, "demo", *rules, autonomy=autonomy)
        c.commit()
    return f.ok(request(f), 201)["approval"]


@pytest.mark.parametrize("rules,autonomy,mode", [
    ([("merge", "auto", None, None)], "supervised", "human"),
    ([("merge", "auto", None, None)], "autonomous", "lead"),
    ([], "supervised", "human"),
], ids=["no rule approves it", "autonomous: the lead", "supervised: a person"])
def test_who_decides_a_merge_with_a_change(f, rules, autonomy, mode):
    gate = gate_of_a_change(f, *rules, autonomy=autonomy)
    assert (gate["status"], gate["mode"]) == ("open", mode)


def test_switched_to_supervised_while_open_the_lead_may_not(f):
    gate = gate_of_a_change(f, autonomy="autonomous")
    flow = f.c.app.state.flow
    with flow.conn() as c:
        set_rules(c, "demo", autonomy="supervised")
        c.commit()
    with flow.conn() as c, pytest.raises(GateError) as e:
        approvals.decide(c, flow.bus, "demo", gate["id"], "approve", decider_kind="lead", decider_id="A-01",
                         reason="looks fine")
    assert e.value.code == "HUMAN_ONLY"


def test_the_gate_says_what_changes_and_why(f):
    [shown] = gate_of_a_change(f)["payload"]["scenario_changes"]
    assert (shown["item"], shown["reason"], shown["quote"]) == ("R-0", WHY, QUOTE)
    assert shown["changes"][0]["new"]["then"] == NEW["then"]


def test_the_feature_is_on(two_items):  # noqa: F811
    assert two_items.c.app.state.flow.scenario_changes
