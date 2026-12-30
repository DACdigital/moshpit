"""A merge whose main is not the commit the merge check ran on: the check runs again first, and only a green one
merges. R-0 is built and tested on main, as in tests/test_acceptance_earlier.py."""

import json

import pytest

from moshpit.flow import checks
from tests.flow_env import PLAN, builder, commit_in
from tests.test_acceptance import scenario_gates, waive
from tests.test_acceptance_earlier import KEEPS, merge_r1, two_items  # noqa: F401 - the fixture

# other.py alone changes nothing, and this sum alone is right: together they break R-0 S1 (two negative numbers)
OTHER = "def fix(x):\n    return abs(x)\n"
USES_OTHER = ("try:\n    from other import fix\nexcept ImportError:\n    def fix(x):\n        return x\n"
              "def add(a, b):\n    return fix(a + b)\n")
TWO_TASKS = {"milestones": [{**PLAN["milestones"][0], "items": [{**PLAN["milestones"][0]["items"][0], "tasks": [
    {"title": "Add other.py", "owns": ["other.py"], "description": "Write other.py.", "role": "backend-dev",
     "covers": [1]},
    {"title": "Implement add()", "owns": ["add.py"], "description": "Write add.py.", "role": "backend-dev",
     "covers": [2]}]}]}]}


def checks_run(f):
    """How many merge checks ran the earlier item."""
    return len(f.sql("SELECT 1 FROM audit_event WHERE action = 'ran earlier acceptance'"))


def status_of(f, gate):
    return f.sql("SELECT status FROM approval WHERE id = ?", gate["id"])[0]["status"]


def merged_into_main(f, tid):
    return f"Merge task/{tid}" in f.git("log", "--format=%s", "refs/heads/main")


def two_green_cards(f):
    """Two tasks of no item, each with an open merge card whose check passed on the same main."""
    f.plan_and_approve_specs(TWO_TASKS)
    f.until(lambda: scenario_gates(f), "scenarios gate")
    f.ok(waive(f, {"note": "not needed here"}), 201)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET item_id = NULL WHERE id IN ('T-1', 'T-2')")
        c.commit()
    for tid, files in (("T-1", {"other.py": OTHER}), ("T-2", {"add.py": USES_OTHER})):
        f.script.on["backend-dev"] = builder(files)
        f.ok(f.post(f"/tasks/{tid}/assign"), 201)
        f.wait_task(tid, "review")
        f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], f"review of {tid}")
    return [f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"] for tid in ("T-1", "T-2")]


def test_the_second_of_two_green_cards_is_refused_when_the_first_merge_makes_it_red(two_items):  # noqa: F811
    f = two_items
    first, second = two_green_cards(f)
    assert f.ok(f.decide(first["id"]))["effects"]["merge"]["outcome"] == "merged"
    said = f.ok(f.decide(second["id"]))["effects"]["merge"]
    assert said["outcome"] == "failed" and said["code"] == "MERGE_CHECK", said
    for words in ("T-2", "R-0 S1", "Negative numbers", "main changed"):
        assert words in said["message"]
    assert status_of(f, second) == "withdrawn" and f.task("T-2")["status"] == "review"
    assert merged_into_main(f, "T-1") and not merged_into_main(f, "T-2")


@pytest.mark.parametrize(("path", "again"), [("notes.txt", 1), (".moshpit/notes.md", 0), (".moshpit/project.yaml", 1)],
                         ids=["a file of the project", "a file of moshpit", "the project settings"])
def test_a_main_that_moved_is_checked_again_and_the_approval_stays(two_items, path, again):  # noqa: F811
    f = two_items
    gate = f.ok(merge_r1(f, KEEPS), 201)["approval"]
    before = checks_run(f)
    old = (f.repo / path).read_text() if (f.repo / path).exists() else ""
    commit_in(f.repo, {path: old + "# a note\n"}, "main moves")
    assert f.ok(f.decide(gate["id"]))["effects"]["merge"]["outcome"] == "merged"
    assert checks_run(f) - before == again
    assert status_of(f, gate) == "approved" and merged_into_main(f, "T-1")


def test_a_main_that_did_not_move_is_not_checked_again(two_items):  # noqa: F811
    f = two_items
    gate = f.ok(merge_r1(f, KEEPS), 201)["approval"]
    before = checks_run(f)
    assert f.ok(f.decide(gate["id"]))["effects"]["merge"]["outcome"] == "merged"
    assert checks_run(f) == before


@pytest.mark.parametrize(("moves", "again"), [(True, 1), (False, 0)], ids=["main moved", "main as checked"])
def test_a_card_raised_again_keeps_the_main_of_its_check(two_items, moves, again):  # noqa: F811
    f = two_items
    gate = f.ok(merge_r1(f, KEEPS), 201)["approval"]
    before = checks_run(f)
    if moves:
        commit_in(f.repo, {"notes.txt": "a note\n"}, "main moves")
    with f.c.app.state.flow.conn() as c:  # the card no longer shows what the branch changes: its yes opens a new card
        c.execute("UPDATE task SET owns = ? WHERE id = 'T-1'", (json.dumps(["other.py"]),))
        c.commit()
    said = f.ok(f.decide(gate["id"]))["effects"]["merge"]
    assert said["outcome"] == "failed" and said["code"] == "BRANCH_MOVED", said
    [new] = f.approvals("merge")
    assert new["id"] != gate["id"] and new["payload"]["reopened"] and checks_run(f) == before
    assert f.ok(f.decide(new["id"]))["effects"]["merge"]["outcome"] == "merged"
    assert checks_run(f) - before == again and merged_into_main(f, "T-1")


def test_a_main_that_moves_during_every_check_is_not_merged_into(two_items, monkeypatch):  # noqa: F811
    f = two_items
    gate = f.ok(merge_r1(f, KEEPS), 201)["approval"]
    ran, real = [], checks.merged_with_main

    def moves_main(*args, **kwargs):
        ran.append(1)
        commit_in(f.repo, {"notes.txt": f"note {len(ran)}\n"}, "main moves")
        return real(*args, **kwargs)

    commit_in(f.repo, {"notes.txt": "a note\n"}, "main moves")
    monkeypatch.setattr(checks, "merged_with_main", moves_main)
    said = f.ok(f.decide(gate["id"]))["effects"]["merge"]
    assert said["outcome"] == "failed" and said["code"] == "MAIN_MOVED", said
    assert len(ran) == 2 and status_of(f, gate) == "approved" and not merged_into_main(f, "T-1")
