"""A person lets one merge go on although scenarios of earlier items do not pass: for the commit that was checked, for
the scenarios that check named, and never silently."""

import pytest

from moshpit.flow import waiver
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from tests.flow_env import commit_in
from tests.test_acceptance_blame import RED_MAIN, error_of, red_on_main
from tests.test_acceptance_earlier import BREAKS, KEEPS, merge_r1, two_items  # noqa: F401 - the fixture
from tests.test_approvals import set_rules

WHY = "the scenario is out of date, a new one is planned"
UI = {"Host": "127.0.0.1", "Sec-Fetch-Site": "same-origin"}  # as moshpit's own page sends it


def waive(f, scenarios=("S1",), item="R-0", note=WHY, tid="T-1", reason=None):
    """As the card sends it: with the reason it showed (here the one the card would show now)."""
    if reason is None:
        with f.c.app.state.flow.conn() as c:
            flow = f.c.app.state.flow
            offer = waiver.offered(c, flow.project(c, "demo"), "T-1")
        reason = next((o["reason"] for o in offer if o["item"] == item), "broke")
    return f.c.post(f"{f.p}/tasks/{tid}/acceptance-waiver", headers=UI,
                    json={"item": item, "scenarios": list(scenarios), "note": note, "reason": reason})


def refused(f, code=422):
    def check(r):
        assert r.status_code == code, r.text
        return r.json()["error"]["code"]
    return check


def test_a_waived_scenario_no_longer_refuses_and_the_gate_names_it(two_items):  # noqa: F811
    f = two_items
    red_on_main(f)
    assert error_of(merge_r1(f, RED_MAIN + "# R-1\n"))[0] == "ACCEPTANCE_RED_ON_MAIN"
    f.ok(waive(f), 201)
    gate = f.ok(f.post("/tasks/T-1/merge-request"), 201)["approval"]
    assert gate["status"] == "open"
    assert gate["payload"]["waived"] == [{"item": "R-0", "scenarios": ["S1"], "note": WHY, "reason": "red"}]
    assert f.sql("SELECT 1 FROM audit_event WHERE action = 'waived scenarios for merge' AND actor_type = 'human'")


def test_the_card_does_not_call_a_waived_scenario_passed(two_items):  # noqa: F811
    """The waived scenario did not pass: the card counts it as waived, not among the passed ones."""
    f = two_items
    red_on_main(f)
    assert error_of(merge_r1(f, RED_MAIN + "# R-1\n"))[0] == "ACCEPTANCE_RED_ON_MAIN"
    f.ok(waive(f), 201)
    p = f.ok(f.post("/tasks/T-1/merge-request"), 201)["approval"]["payload"]
    assert p["acceptance"] == [{"item": "R-1", "passed": 2, "total": 2, "own": True},
                               {"item": "R-0", "passed": 0, "total": 1, "waived": 1}]


def test_a_broken_scenario_can_be_waived_too(two_items):  # noqa: F811
    f = two_items
    assert error_of(merge_r1(f, BREAKS))[0] == "MERGE_CHECK"
    f.ok(waive(f), 201)
    assert f.ok(f.post("/tasks/T-1/merge-request"), 201)["approval"]["payload"]["waived"][0]["item"] == "R-0"


def test_a_waiver_holds_for_the_commit_that_was_checked_only(two_items):  # noqa: F811
    f = two_items
    merge_r1(f, BREAKS)
    f.ok(waive(f), 201)
    checked = f.git("rev-parse", "task/T-1")
    commit_in(f.task("T-1")["worktree_path"], {"more.py": "X = 1\n"})
    with f.c.app.state.flow.conn() as c:
        assert waiver.waived(c, "demo", "T-1", checked) == {("R-0", "S1", k): WHY for k in waiver.NAMED}  # it broke
        assert waiver.waived(c, "demo", "T-1", f.git("rev-parse", "task/T-1")) == {}
    assert refused(f)(waive(f)) == "NOTHING_TO_WAIVE"  # the check ran on the commit before


def test_only_what_the_last_refused_check_named_can_be_waived(two_items):  # noqa: F811
    f = two_items
    red_on_main(f)
    merge_r1(f, RED_MAIN + "# R-1\n")
    assert refused(f)(waive(f, ["S1", "S9"])) == "NOTHING_TO_WAIVE"
    assert refused(f)(waive(f, item="R-1")) == "NOTHING_TO_WAIVE"
    assert refused(f)(waive(f, [])) == "NOTHING_TO_WAIVE"
    assert refused(f)(waive(f, note="   ")) == "NOTE_REQUIRED"
    assert refused(f, 404)(waive(f, tid="T-99"))
    assert not f.sql("SELECT 1 FROM audit_event WHERE action = 'waived scenarios for merge'")


def test_a_task_no_check_has_refused_has_nothing_to_waive(two_items):  # noqa: F811
    f = two_items
    f.ok(merge_r1(f, KEEPS), 201)
    assert refused(f)(waive(f)) == "NOTHING_TO_WAIVE"


def test_a_program_cannot_waive(two_items):  # noqa: F811
    f = two_items
    red_on_main(f)
    merge_r1(f, RED_MAIN + "# R-1\n")
    body = {"item": "R-0", "scenarios": ["S1"], "note": WHY, "reason": "red"}
    for headers in ({"Host": "127.0.0.1"}, UI | {"Sec-Fetch-Site": "cross-site"}):  # a script, another web page
        r = f.c.post(f"{f.p}/tasks/T-1/acceptance-waiver", json=body, headers=headers)
        assert r.status_code == 403, r.text
    assert not f.sql("SELECT 1 FROM audit_event WHERE action = 'waived scenarios for merge'")


def test_no_gate_rule_approves_a_merge_with_a_waiver(two_items):  # noqa: F811
    f = two_items
    with f.c.app.state.flow.conn() as c:
        set_rules(c, "demo", ("merge", "auto", None, None), autonomy="supervised")
        c.commit()
    merge_r1(f, BREAKS)
    f.ok(waive(f), 201)
    gate = f.ok(f.post("/tasks/T-1/merge-request"), 201)["approval"]
    assert (gate["status"], gate["mode"]) == ("open", "human")


def test_a_gate_raised_again_for_the_same_commit_still_names_the_waiver(two_items):  # noqa: F811
    f = two_items
    merge_r1(f, BREAKS)
    f.ok(waive(f), 201)
    gate = f.ok(f.post("/tasks/T-1/merge-request"), 201)["approval"]
    with f.c.app.state.flow.conn() as c:  # what the gate says it changes is wrong now: the yes raises it again
        c.execute("UPDATE task SET owns = ? WHERE id = 'T-1'", ('["other.py"]',))
        c.commit()
    f.ok(f.decide(gate["id"]))
    again, = f.until(lambda: [g for g in f.approvals("merge") if g["id"] != gate["id"] and g["status"] == "open"],
                     "the gate raised again")
    assert again["payload"]["waived"] == gate["payload"]["waived"]


def test_a_failure_that_names_no_scenario_cannot_be_waived_away():
    lists = {"broke": [{"item": "R-0", "scenarios": []}],
             "red": [{"item": "R-2", "scenarios": [{"id": "S1"}, {"id": "S2"}]}], "not_run": []}
    taken = waiver.apply(lists, {("R-0", "S1", "broke"): "why", ("R-2", "S2", "red"): "why"})
    assert taken == [{"item": "R-2", "scenarios": ["S2"], "note": "why", "reason": "red"}]
    assert lists == {"broke": [{"item": "R-0", "scenarios": []}],
                     "red": [{"item": "R-2", "scenarios": [{"id": "S1"}]}], "not_run": []}


def test_the_stuck_card_offers_what_the_last_refused_check_named(two_items):  # noqa: F811
    f = two_items
    red_on_main(f)
    merge_r1(f, RED_MAIN + "# R-1\n")
    with f.c.app.state.flow.conn() as c:
        project = f.c.app.state.flow.project(c, "demo")
        assert waiver.offered(c, project, "T-1") == [{"item": "R-0", "reason": "red", "scenarios": ["S1"]}]
        assert waiver.offered(c, project, "T-2") == []  # no check has refused it
    f.ok(waive(f), 201)
    with f.c.app.state.flow.conn() as c:
        assert waiver.offered(c, project, "T-1") == []  # already waived
    assert f.get("/next").json()["action"].get("waivable") is None


def test_a_missing_branch_offers_nothing(two_items):  # noqa: F811
    f = two_items
    red_on_main(f)
    merge_r1(f, RED_MAIN + "# R-1\n")
    with f.c.app.state.flow.conn() as c:
        project = f.c.app.state.flow.project(c, "demo")
    f.git("update-ref", "-d", "refs/heads/task/T-1")
    with f.c.app.state.flow.conn() as c:
        assert waiver.offered(c, project, "T-1") == []  # no branch: nothing to offer, and /next still answers


def test_the_stuck_card_offers_nothing_once_nothing_is_left_to_waive(two_items):  # noqa: F811
    f = two_items
    red_on_main(f)
    merge_r1(f, RED_MAIN + "# R-1\n")
    with f.c.app.state.flow.conn() as c:  # the review step stopped on it
        c.execute("UPDATE approval SET status = 'withdrawn' WHERE status = 'open'")
        c.commit()
    f.c.portal.call(f.c.app.state.flow.review_step_failed, "demo", "T-1", "ACCEPTANCE_RED_ON_MAIN", "R-0 S1 is red")
    action = f.get("/next").json()["action"]
    assert action["retry_task"] == "T-1" and action["waivable"] == [{"item": "R-0", "reason": "red", "scenarios": ["S1"]}]
    f.ok(waive(f), 201)
    action = f.get("/next").json()["action"]
    assert action["retry_task"] == "T-1" and "waivable" not in action


@pytest.mark.parametrize("setup,when,by", [
    pytest.param({"autonomy": "autonomous"}, "before", "lead", id="the lead of an autonomous project"),
    pytest.param({"autonomy": "autonomous"}, "after", "lead", id="switched to autonomous while open"),
    pytest.param({"rule": "lead"}, "before", "lead", id="a rule gives merges to the lead"),
    pytest.param({}, "before", "mcp", id="an outside agent"),
])
def test_only_a_person_approves_a_merge_with_a_waiver(two_items, setup, when, by):  # noqa: F811
    f = two_items
    flow = f.c.app.state.flow

    def apply_setup():
        with flow.conn() as c:
            rules = [("merge", setup["rule"], None, None)] if "rule" in setup else []
            set_rules(c, "demo", *rules, autonomy=setup.get("autonomy", "supervised"))
            c.execute("UPDATE project SET mcp_can_decide = 1")
            c.commit()

    merge_r1(f, BREAKS)
    f.ok(waive(f), 201)
    if when == "before":
        apply_setup()
    gate = f.ok(f.post("/tasks/T-1/merge-request"), 201)["approval"]
    if when == "after":
        apply_setup()
    assert gate["mode"] == "human"
    with flow.conn() as c, pytest.raises(GateError) as e:
        approvals.decide(c, flow.bus, "demo", gate["id"], "approve", decider_kind=by,
                         decider_id="A-01" if by == "lead" else "outside", reason="looks fine")
    assert e.value.code == "HUMAN_ONLY"
    assert f.get(f"/approvals/{gate['id']}").json()["status"] == "open"


def test_a_waiver_for_what_could_not_run_does_not_let_a_break_through(two_items):  # noqa: F811
    f = two_items
    f.c.app.state.flow.earlier_limit_s = 0
    assert error_of(merge_r1(f, BREAKS))[0] == "ACCEPTANCE_NOT_RUN"
    f.ok(waive(f), 201)
    f.c.app.state.flow.earlier_limit_s = 600
    assert error_of(f.post("/tasks/T-1/merge-request"))[0] == "MERGE_CHECK"  # now it ran: the branch breaks it
    assert not [g for g in f.approvals("merge") if g["status"] == "open"]
    with f.c.app.state.flow.conn() as c:
        offer = waiver.offered(c, f.c.app.state.flow.project(c, "demo"), "T-1")
    assert offer == [{"item": "R-0", "reason": "broke", "scenarios": ["S1"]}]  # asked again, and why


@pytest.mark.parametrize("given,covers", [("broke", {"broke", "red", "not_run"}), ("red", {"red", "not_run"}),
                                          ("not_run", {"red", "not_run"})])
def test_what_a_waiver_covers(given, covers):
    for found in waiver.NAMED:
        lists = {k: [{"item": "R-0", "scenarios": [{"id": "S1"}]}] if k == found else [] for k in waiver.NAMED}
        waiver.apply(lists, {("R-0", "S1", k): "why" for k in waiver.covered_by(given)})
        assert (not lists[found]) is (found in covers)


def test_a_waiver_sent_twice_is_not_refused(two_items):  # noqa: F811
    f = two_items
    merge_r1(f, BREAKS)
    f.ok(waive(f), 201)
    f.ok(waive(f), 201)  # the retry after it failed, and the person pressed the button again


def test_a_reason_the_person_was_not_shown_is_refused(two_items):  # noqa: F811
    f = two_items
    merge_r1(f, BREAKS)  # now the check says the branch broke it
    assert refused(f, 409)(waive(f, reason="not_run")) == "REASON_CHANGED"  # the card was from before
    assert refused(f)(waive(f, reason="whatever")) == "VALIDATION_ERROR"
    assert not f.sql("SELECT 1 FROM audit_event WHERE action = 'waived scenarios for merge'")
