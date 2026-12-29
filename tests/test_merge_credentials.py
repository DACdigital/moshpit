"""A key or a seat credential in any commit of a task branch stops its merge: the task is stuck, no builder is started
and nothing reaches main. Every key here is FAKE and built from parts."""

import copy

import pytest

from moshpit import push_scan
from tests.flow_env import PLAN, commit_in
from tests.test_flow import manual  # noqa: F401  (fixture)
from tests.test_merge_stall import PID, _ask, _lead_notices, _stuck_cause, ready  # noqa: F401  (fixture)

START, REST = "glpat-", "a1" * 10
KEY = START + REST
SEAT = "sk-ant-" + "oat01-" + "FAKE"

PLANTS = {  # the commits after the builder's own: (files, message)
    "in the final diff": [({"b.txt": f"{KEY}\n"}, "work")],
    "added, then removed": [({"b.txt": f"{KEY}\n"}, "work"), ({"b.txt": "clean\n"}, "clean up")],
    "only in a message": [({"b.txt": "clean\n"}, f"use {KEY}")],
    "a seat credential, then removed": [({"b.txt": f"{SEAT}\n"}, "work"), ({"b.txt": "clean\n"}, "clean up")],
}


def _plant(f, tid, commits):
    """Returns the id of the first commit made: the one with the key."""
    wt = f.task(tid)["worktree_path"]
    ids = []
    for files, message in commits:
        commit_in(wt, files, message)
        ids.append(f.git("rev-parse", f"task/{tid}"))
    f.ok(f.post(f"/tasks/{tid}/checks/run"))
    return ids[0]


def _refusal_is_complete(text, tid, sha):
    assert sha[:12] in text and "cannot be fixed" in text
    assert f"tasks/{tid}/transition" in text and "planning/start" in text  # not cut or replaced on the card
    assert REST not in text and SEAT not in text


@pytest.mark.parametrize("commits", PLANTS.values(), ids=PLANTS)
def test_a_key_in_any_commit_sticks_the_task_and_starts_no_builder(ready, commits):  # noqa: F811
    f, flow, tid = ready
    sha = _plant(f, tid, commits)
    main = f.git("rev-parse", "main")
    builds = [role for role, _ in f.script.calls].count("backend-dev")
    _ask(f, flow, tid)
    cause = _stuck_cause(f, tid)
    _refusal_is_complete(cause, tid, sha)
    assert ("seat token value" if SEAT in str(commits) else "GitLab token") in cause
    f.until(lambda: _lead_notices(f, tid), "the lead is told")
    assert len(_lead_notices(f, tid)) == 1
    assert [role for role, _ in f.script.calls].count("backend-dev") == builds
    assert not f.approvals("merge") and f.git("rev-parse", "main") == main
    assert f.post(f"/tasks/{tid}/retry-review").status_code == 409  # another review cannot help
    assert not f.get("/next").json()["action"].get("retry_task")


def test_a_merge_asked_for_by_hand_is_refused_the_same_way(ready):  # noqa: F811
    f, _, tid = ready
    sha = _plant(f, tid, PLANTS["added, then removed"])
    r = f.post(f"/tasks/{tid}/merge-request")
    assert r.status_code == 409 and r.json()["error"]["code"] == "MERGE_CREDENTIAL"
    _refusal_is_complete(r.json()["error"]["message"], tid, sha)
    f.wait_task(tid, "stuck")
    assert not f.approvals("merge")


def test_a_key_that_comes_after_the_merge_gate_does_not_reach_main(ready):  # noqa: F811
    f, _, tid = ready
    gate = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    main = f.git("rev-parse", "main")
    commit_in(f.task(tid)["worktree_path"], {"b.txt": f"{KEY}\n"})
    f.decide(gate["id"])
    f.wait_task(tid, "stuck")
    assert f.git("rev-parse", "main") == main
    assert not f.approvals("merge")  # no new gate for a branch that cannot be merged


def test_a_fake_key_built_from_parts_is_merged(ready):  # noqa: F811
    f, _, tid = ready
    _plant(f, tid, [({"b.py": f'KEY = "{START}" + "{REST}"\n'}, "a fake key, from parts")])
    gate = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    f.ok(f.decide(gate["id"]))
    f.wait_task(tid, "done")
    assert START in f.git("show", "main:b.py")


@pytest.mark.parametrize("name", ["CLAUDE_CODE_" + "OAUTH_TOKEN", "~/.claude/.credentials" + ".json"], ids=["variable", "file"])
def test_the_name_of_a_seat_credential_blocks_only_while_it_is_in_the_final_diff(ready, name):  # noqa: F811
    """A name is no key: the builder takes it out again, and the branch can be merged."""
    f, _, tid = ready
    _plant(f, tid, [({"b.txt": f"{name}\n"}, "work")])
    r = f.post(f"/tasks/{tid}/merge-request")
    assert r.status_code == 409 and r.json()["error"]["code"] != "MERGE_CREDENTIAL"
    _plant(f, tid, [({"b.txt": "clean\n"}, "clean up")])
    f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)


def test_commits_that_cannot_be_read_stop_the_merge(ready, monkeypatch):  # noqa: F811
    f, flow, tid = ready

    def too_large(*a, **k):
        raise push_scan.ScanFailed(push_scan.ScanFailed.TOO_LARGE)

    monkeypatch.setattr(push_scan, "find_in_clone", too_large)
    _ask(f, flow, tid)
    assert "too large to be checked for credentials" in _stuck_cause(f, tid)
    assert not f.approvals("merge")


def test_the_two_steps_the_refusal_names_start_the_work_on_a_new_branch(ready):  # noqa: F811
    f, flow, tid = ready
    _plant(f, tid, PLANTS["in the final diff"])
    _ask(f, flow, tid)
    assert f.task(tid)["status"] == "stuck"
    f.ok(f.post(f"/tasks/{tid}/transition", {"to": "cancelled"}))
    again = copy.deepcopy(PLAN)
    again["milestones"][0]["items"][0]["tasks"][0]["title"] = "Implement add() again"
    prompts = []

    async def planner(client, text, tools):
        prompts.append(text)
        await tools.plan_write(again)

    f.script.on["planner"] = planner
    for run in f.sql("SELECT id, agent_id FROM run WHERE agent_id IN (SELECT id FROM agent WHERE role_id = 'planner')"):
        f.post(f"/runs/{run['id']}/stop")  # the first planner of this fake crew never ends its run
    f.ok(f.post("/planning/start", {"note": f"Do the work of {tid} again as a new task with a new title."}), 201)
    f.until(lambda: len(f.get("/tasks").json()["items"]) == 2, "the new task")
    new = f.get("/tasks").json()["items"][1]
    assert new["id"] != tid and new["branch"] == f"task/{new['id']}" and new["owns"]
    assert f"Do the work of {tid} again" in prompts[0]
