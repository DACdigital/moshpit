"""In autonomous mode a merge gate that is raised again must not wait for a person, or an unattended run stops."""

import copy

import pytest

from moshpit import db
from tests.flow_env import PLAN, commit_in
from tests.test_review_outside_owns import _reviewed


@pytest.fixture
def build_flow(build_api):
    client, f = build_api()
    with client:
        yield f


def _open_merge_gates(f) -> list[dict]:
    return [a for a in f.get("/approvals", params={"status": "open"}).json()["items"] if a["gate"] == "merge"]


def _gate_in_autonomous_mode(f) -> tuple[str, dict]:
    tid, _ = _reviewed(f, "nit")
    with db.connect(f.c.app.state.db_path) as c:
        c.execute("UPDATE project SET autonomy = 'autonomous' WHERE id = 'demo'")
        c.commit()
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert a["mode"] == "lead"
    return tid, a


def _reopened(f, first: dict) -> dict:
    return f.until(lambda: [g for g in _open_merge_gates(f) if g["id"] != first["id"]], "the reopened gate")[0]


def test_a_replan_that_changes_owns_while_the_gate_is_open(build_flow):
    f = build_flow
    tid, a = _gate_in_autonomous_mode(f)
    narrowed = copy.deepcopy(PLAN)
    narrowed["milestones"][0]["items"][0]["tasks"][0]["owns"] = ["other.py"]

    planner = next(x["id"] for x in f.get("/agents").json()["items"] if x["role_id"] == "planner")
    f.c.portal.call(lambda: f.c.app.state.flow.plan_write("demo", planner, narrowed))  # the planner tool of a replan
    f.until(lambda: "other.py" in str(f.task(tid)["owns"]), "the new owns")
    f.decide(a["id"])
    new = _reopened(f, a)
    assert new["payload"]["same_commit"] is True
    assert new["mode"] == "lead"


def test_a_commit_in_the_task_folder_after_the_builder_run_ended(build_flow):
    f = build_flow
    tid, a = _gate_in_autonomous_mode(f)
    f.until(lambda: not f.sql("SELECT r.id FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
                              " WHERE a.role_id = 'backend-dev' AND r.status = 'running'"), "the builder run is over")
    commit_in(f.task(tid)["worktree_path"], {"late.py": "Y = 2\n"})  # by hand: no step of moshpit does this
    f.decide(a["id"])
    new = _reopened(f, a)
    assert new["payload"]["same_commit"] is False
    assert new["mode"] == "lead"
