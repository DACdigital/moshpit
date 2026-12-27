"""A person lets one merge go on although scenarios of earlier items do not pass: for the commit that was checked, for
the scenarios that check named, and never silently."""

from tests.conftest import run_git
from tests.flow_env import commit_in
from tests.test_acceptance_blame import RED_MAIN, error_of, red_on_main
from tests.test_acceptance_earlier import BREAKS, merge_r1, two_items  # noqa: F401 - the fixture

WHY = "the scenario is out of date, a new one is planned"


def waive(f, scenarios=("S1",), item="R-0", note=WHY, tid="T-1"):
    return f.post(f"/tasks/{tid}/acceptance-waiver", json={"item": item, "scenarios": list(scenarios), "note": note})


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


def test_a_new_commit_voids_the_waiver(two_items):  # noqa: F811
    f = two_items
    red_on_main(f)
    merge_r1(f, RED_MAIN + "# R-1\n")
    f.ok(waive(f), 201)
    commit_in(f.task("T-1")["worktree_path"], {"more.py": "X = 1\n"})
    run_git(f.task("T-1")["worktree_path"], "status")
    r = f.post("/tasks/T-1/merge-request")
    assert r.status_code == 409 and not f.approvals("merge")


def test_only_what_the_last_refused_check_named_can_be_waived(two_items):  # noqa: F811
    f = two_items
    assert refused(f)(waive(f)) == "NOTHING_TO_WAIVE"  # no check has refused this task yet
    red_on_main(f)
    merge_r1(f, RED_MAIN + "# R-1\n")
    assert refused(f)(waive(f, ["S1", "S9"])) == "NOTHING_TO_WAIVE"
    assert refused(f)(waive(f, item="R-1")) == "NOTHING_TO_WAIVE"
    assert refused(f)(waive(f, [])) == "NOTHING_TO_WAIVE"
    assert refused(f)(waive(f, note="   ")) == "NOTE_REQUIRED"
    assert refused(f, 404)(waive(f, tid="T-99"))
    assert not f.sql("SELECT 1 FROM audit_event WHERE action = 'waived scenarios for merge'")


def test_a_program_cannot_waive(two_items):  # noqa: F811
    f = two_items
    red_on_main(f)
    merge_r1(f, RED_MAIN + "# R-1\n")
    r = f.c.post("/v1/projects/demo/tasks/T-1/acceptance-waiver",
                 json={"item": "R-0", "scenarios": ["S1"], "note": WHY}, headers={"origin": "https://example.invalid"})
    assert r.status_code == 403, r.text
    assert not f.sql("SELECT 1 FROM audit_event WHERE action = 'waived scenarios for merge'")
