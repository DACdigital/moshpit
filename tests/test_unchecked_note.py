"""A quiet line says when an item is merged without an acceptance check: nobody can write it, its spec has no
criteria, or a person waived it. It is on the project page and on the merge card; merging goes on."""

import pytest

from moshpit.flow import acceptance
from tests.flow_env import GOOD_ADD, PLAN, builder
from tests.test_acceptance import (acc, approve_all, scenario_gates,  # noqa: F401  (acc is a fixture)
                                   to_scenario_gate, waive)

NO_PO = "Acceptance is not checked: no agent has the po-agent role."
NO_TESTER = "Acceptance is not checked: the project has no test-agent role."
NO_CRITERIA = "No acceptance check for R-1: the spec has no criteria."
WAS_SKIPPED = "No acceptance check for R-1: no agent had the po-agent role when it was planned."
HAD_NO_TESTER = "No acceptance check for R-1: the project had no test-agent role when its scenarios were approved."
WAS_WAIVED = "No acceptance check for R-1: a person waived its acceptance."


def sql(f, text):
    with f.c.app.state.flow.conn() as c:
        c.execute(text)
        c.commit()


def no_agent(f, role):
    sql(f, f"UPDATE agent SET def_status = 'retired' WHERE role_id = '{role}'")


def no_role(f, role):
    sql(f, f"UPDATE role SET status = 'retired' WHERE id = '{role}'")


def lines(f):
    return f.get("/next").json()["unchecked"]


def merge_gate(f):
    f.script.on["reviewer"] = approve_all
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD + "# built\n"})
    f.ok(f.post("/tasks/T-1/assign"), 201)
    f.wait_task("T-1", "review")
    f.until(lambda: f.get("/tasks/T-1/checks").json()["reviews"], "review of T-1")
    return f.ok(f.post("/tasks/T-1/merge-request"), 201)["approval"]["payload"]


def test_without_an_agent_for_the_po_role_the_item_merges_and_both_cards_say_so(acc):  # noqa: F811
    f = acc
    assert lines(f) == []
    no_agent(f, "po-agent")
    assert lines(f) == [{"text": NO_PO, "crew": True}]
    f.plan_and_approve_specs()
    f.until(lambda: f.get("/acceptance/items/R-1").json()["status"] == "skipped", "skipped")
    assert lines(f) == [{"text": NO_PO, "crew": True}, {"text": WAS_SKIPPED, "crew": False}]
    assert merge_gate(f)["unchecked"] == [{"text": WAS_SKIPPED, "crew": False}]


@pytest.mark.parametrize(("break_it", "said"), [
    (lambda f: no_role(f, "test-agent"), [{"text": NO_TESTER, "crew": False}]),  # Add an agent cannot pick it
    (lambda f: no_agent(f, "test-agent"), []),           # its test task waits for an agent: not unchecked
    (lambda f: (no_role(f, "po-agent"), no_agent(f, "po-agent")), []),            # an older project: acceptance stays off without a word
], ids=["no test-agent role", "no test agent", "no po-agent role"])
def test_the_project_page_names_the_missing_writer(acc, break_it, said):  # noqa: F811
    break_it(acc)
    assert lines(acc) == said


def test_a_spec_without_criteria_is_named_on_both_cards(acc):  # noqa: F811
    f = acc
    f.scenarios, f.note = [], "The spec has no acceptance criteria."

    async def planner(client, text, tools):
        await tools.plan_write(PLAN)
    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    ids = f.until(lambda: [a["id"] for a in f.approvals("spec")], "spec gates")
    sql(f, "UPDATE spec SET body = 'Context only.' WHERE item_id = 'R-1'")
    for aid in ids:
        f.ok(f.decide(aid))
    gate = f.until(lambda: scenario_gates(f), "scenarios gate")[0]
    assert lines(f) == [] == unchecked(f, "R-1")  # the person has not agreed yet that there is nothing to check
    f.ok(f.decide(gate["id"]))
    assert lines(f) == [{"text": NO_CRITERIA, "crew": False}]
    no_agent(f, "po-agent")
    both = [{"text": NO_PO, "crew": True}, {"text": NO_CRITERIA, "crew": False}]
    assert lines(f) == both
    assert merge_gate(f)["unchecked"] == both[1:]  # this item's own reason, not who could write scenarios
    sql(f, "UPDATE task SET status = 'done' WHERE id = 'T-1'")
    assert lines(f) == both[:1]  # nothing of R-1 is left to merge


def test_a_checked_item_has_no_line(acc):  # noqa: F811
    f = acc
    f.plan_and_approve_specs()
    f.ok(f.decide(f.until(lambda: scenario_gates(f), "scenarios gate")[0]["id"]))
    no_agent(f, "po-agent")  # later: this item has its scenarios and its test task
    f.wait_task("T-2", "ready")
    assert lines(f) == [{"text": NO_PO, "crew": True}]
    assert unchecked(f, "R-1") == []


def unchecked(f, item=None):
    with f.c.app.state.flow.conn() as c:
        return acceptance.unchecked(c, f.c.app.state.flow.project(c, "demo"), item)


def test_a_waived_item_is_named_but_a_project_with_acceptance_off_says_nothing(acc):  # noqa: F811
    f = acc
    no_agent(f, "po-agent")
    f.plan_and_approve_specs()
    f.until(lambda: f.get("/acceptance/items/R-1").json()["status"] == "skipped", "skipped")
    assert unchecked(f, "R-1") != []
    sql(f, "UPDATE scenario_set SET status = 'waived'")  # a person has decided about this item: the card says so
    assert unchecked(f, "R-1") == [{"text": WAS_WAIVED, "crew": False}]
    y = f.repo / ".moshpit" / "project.yaml"
    y.write_text(y.read_text() + "acceptance: false\n")
    assert unchecked(f) == [] and lines(f) == []


def test_a_waived_item_says_so_on_its_merge_card(acc):  # noqa: F811
    f = acc
    f.ok(f.decide(to_scenario_gate(f)["id"]))
    f.ok(waive(f, {"note": "no browser here"}), 201)  # the person gives up the check of this item
    assert unchecked(f, "R-1") == [{"text": WAS_WAIVED, "crew": False}]
    p = merge_gate(f)
    assert p["unchecked"] == [{"text": WAS_WAIVED, "crew": False}]
    assert "acceptance" not in p  # nothing ran, so the card claims no scenario passed


def test_a_task_of_no_item_has_no_line(acc):  # noqa: F811
    f = acc
    f.plan_and_approve_specs()
    no_agent(f, "po-agent")
    sql(f, "UPDATE task SET item_id = NULL WHERE id = 'T-1'")
    assert "unchecked" not in merge_gate(f)


def test_an_agent_added_later_does_not_take_the_line_of_a_skipped_item_away(acc):  # noqa: F811
    f = acc
    no_agent(f, "po-agent")
    f.plan_and_approve_specs()
    f.until(lambda: f.get("/acceptance/items/R-1").json()["status"] == "skipped", "skipped")
    sql(f, "UPDATE agent SET def_status = 'active' WHERE role_id = 'po-agent'")
    assert lines(f) == unchecked(f, "R-1") == [{"text": WAS_SKIPPED, "crew": False}]


def test_a_role_added_later_does_not_take_the_line_of_an_item_without_a_test_task_away(acc):  # noqa: F811
    f = acc
    no_role(f, "test-agent")
    f.plan_and_approve_specs()
    f.ok(f.decide(f.until(lambda: scenario_gates(f), "scenarios gate")[0]["id"]))
    sql(f, "UPDATE role SET status = 'active' WHERE id = 'test-agent'")
    assert lines(f) == unchecked(f, "R-1") == [{"text": HAD_NO_TESTER, "crew": False}]


def test_a_project_without_the_po_role_says_nothing_about_a_skipped_item(acc):  # noqa: F811
    f = acc
    no_role(f, "po-agent")
    no_agent(f, "po-agent")
    f.plan_and_approve_specs()
    f.until(lambda: f.get("/acceptance/items/R-1").json()["status"] == "skipped", "skipped")
    assert lines(f) == unchecked(f, "R-1") == []
