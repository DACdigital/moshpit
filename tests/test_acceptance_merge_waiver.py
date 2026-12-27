"""A person lets one merge go on although scenarios of earlier items do not pass: for the commit that was checked, for
the scenarios that check named, and never silently."""

from moshpit.flow import waiver
from tests.flow_env import commit_in
from tests.test_acceptance_blame import RED_MAIN, error_of, red_on_main
from tests.test_acceptance_earlier import BREAKS, KEEPS, merge_r1, two_items  # noqa: F401 - the fixture
from tests.test_approvals import set_rules

WHY = "the scenario is out of date, a new one is planned"
UI = {"Host": "127.0.0.1", "Sec-Fetch-Site": "same-origin"}  # as moshpit's own page sends it


def waive(f, scenarios=("S1",), item="R-0", note=WHY, tid="T-1"):
    return f.c.post(f"{f.p}/tasks/{tid}/acceptance-waiver", headers=UI,
                    json={"item": item, "scenarios": list(scenarios), "note": note})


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
    assert gate["payload"]["waived"] == [{"item": "R-0", "scenarios": ["S1"], "note": WHY}]
    assert f.sql("SELECT 1 FROM audit_event WHERE action = 'waived scenarios for merge' AND actor_type = 'human'")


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
        assert waiver.waived(c, "demo", "T-1", checked) == {("R-0", "S1"): WHY}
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
    body = {"item": "R-0", "scenarios": ["S1"], "note": WHY}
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
    taken = waiver.apply(lists, {("R-0", "S1"): "why", ("R-2", "S2"): "why"})
    assert taken == [{"item": "R-2", "scenarios": ["S2"], "note": "why"}]
    assert lists == {"broke": [{"item": "R-0", "scenarios": []}],
                     "red": [{"item": "R-2", "scenarios": [{"id": "S1"}]}], "not_run": []}


def test_the_stuck_card_offers_what_the_last_refused_check_named(two_items):  # noqa: F811
    f = two_items
    red_on_main(f)
    merge_r1(f, RED_MAIN + "# R-1\n")
    with f.c.app.state.flow.conn() as c:
        project = f.c.app.state.flow.project(c, "demo")
        assert waiver.offered(c, project, "T-1") == [{"item": "R-0", "scenarios": ["S1"]}]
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
    assert action["retry_task"] == "T-1" and action["waivable"] == [{"item": "R-0", "scenarios": ["S1"]}]
    f.ok(waive(f), 201)
    action = f.get("/next").json()["action"]
    assert action["retry_task"] == "T-1" and "waivable" not in action
