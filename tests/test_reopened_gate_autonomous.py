"""In autonomous mode a merge gate that is raised again for the same commit, because it showed wrong facts, goes to the
lead: a person would stop an unattended run. So does a gate for a new commit. What only a person may approve still goes to a person."""

import contextlib
import functools
import json

import pytest

from moshpit import db
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from tests.flow_env import commit_in
from tests.test_mobilecheck import CONFIG, fake, settings, to_review  # noqa: F401  (fake is a fixture)
from tests.test_review_outside_owns import _reviewed

STOPPED = "raised again 3 times in a row"


@pytest.fixture
def build_flow(build_api):
    client, f = build_api()
    with client:
        yield f


def _open_merge_gates(f) -> list[dict]:
    return [a for a in f.get("/approvals", params={"status": "open"}).json()["items"] if a["gate"] == "merge"]


def _set(f, query: str, *args) -> None:
    with db.connect(f.c.app.state.db_path) as c:
        c.execute(query, args)
        c.commit()


def _gate(f, autonomy: str = "autonomous") -> tuple[str, dict]:
    tid, _ = _reviewed(f, "nit")

    async def planner(client, text, tools):  # a plan written after a decision would set the owns back
        pass

    f.script.on["planner"] = planner
    _set(f, "UPDATE project SET autonomy = ? WHERE id = 'demo'", autonomy)
    return tid, f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]


def _owns(f, tid: str, *owns: str) -> None:
    """The plan changes what the task owns while its gate is open: the gate then shows the wrong files."""
    _set(f, "UPDATE task SET owns = ? WHERE project_id = 'demo' AND id = ?", json.dumps(list(owns)), tid)


def _lead_approves(f, a: dict) -> None:
    decide = functools.partial(f.c.app.state.gate_client.decide, a["id"], "approve", "fine", "A-01", project_id="demo")
    with contextlib.suppress(GateError):  # the merge that follows may be refused: the gate is raised again
        f.c.portal.call(decide)  # on the server's loop, as the lead's tool does: what follows runs there


def _reopened(f, *seen: dict) -> dict:
    old = {a["id"] for a in seen}
    return f.until(lambda: [g for g in _open_merge_gates(f) if g["id"] not in old], "the reopened gate")[0]


def test_wrong_facts_on_the_same_commit_go_to_the_lead_who_can_merge(build_flow):
    f = build_flow
    tid, a = _gate(f)
    _owns(f, tid, "other.py")
    _lead_approves(f, a)
    new = _reopened(f, a)
    assert new["mode"] == "lead" and new["payload"]["same_commit"] is True
    assert new["payload"]["outside_owns"] == ["add.py", "extra.py"]
    _lead_approves(f, new)
    f.wait_task(tid, "done")


def test_in_supervised_mode_a_person_still_decides(build_flow):
    f = build_flow
    tid, a = _gate(f, "supervised")
    _owns(f, tid, "other.py")
    f.decide(a["id"])
    assert _reopened(f, a)["mode"] == "human"


def test_in_supervised_mode_a_lead_rule_does_not_get_a_gate_raised_again(build_flow):
    f = build_flow
    tid, a = _gate(f, "supervised")
    _set(f, "UPDATE gate_rule SET mode = 'lead' WHERE project_id = 'demo' AND gate = 'merge'")
    _owns(f, tid, "other.py")
    f.decide(a["id"])
    assert _reopened(f, a)["mode"] == "human"


def test_after_a_new_commit_the_lead_gets_the_gate_with_the_changes(build_flow):
    f = build_flow
    tid, a = _gate(f)
    f.c.app.state.flow.auto_merge_request = True  # as in the app; build_flow turns it off
    commit_in(f.task(tid)["worktree_path"], {"late.py": "Y = 2\n"})
    f.decide(a["id"])
    new = _reopened(f, a)
    assert new["mode"] == "lead" and new["payload"]["since_review"]["files"] == ["late.py"]
    _owns(f, tid, "other.py")
    _lead_approves(f, new)
    again = _reopened(f, a, new)  # raised again for the same commit: it shows them too
    assert again["payload"]["same_commit"] is True and again["payload"]["since_review"]["files"] == ["late.py"]


@pytest.mark.parametrize("autonomy, mode", [("supervised", "human"), ("autonomous", "lead")])
def test_after_a_mobile_check_a_gate_raised_again_is_the_leads_only_in_an_autonomous_project(build_flow, fake, autonomy,  # noqa: F811
                                                                                             mode):
    f = build_flow
    settings(f, **CONFIG)
    f.ok(f.c.put(f.p + "/autonomy", json={"autonomy": autonomy}))
    tid = to_review(f, "frontend-dev")
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    _owns(f, tid, "other.py")
    f.decide(a["id"])
    new = _reopened(f, a)
    assert new["mode"] == mode and new["payload"].get("mobile_checked", False) is (mode == "lead")


def test_a_switch_to_supervised_takes_an_open_gate_raised_again_back(build_flow):
    f = build_flow
    tid, a = _gate(f)
    _set(f, "UPDATE gate_rule SET mode = 'lead' WHERE project_id = 'demo' AND gate = 'merge'")
    _owns(f, tid, "other.py")
    f.decide(a["id"])
    assert _reopened(f, a)["mode"] == "lead"
    f.ok(f.c.put(f.p + "/autonomy", json={"autonomy": "supervised"}))
    assert _open_merge_gates(f)[0]["mode"] == "human"


def test_a_deny_rule_added_meanwhile_stops_the_new_gate(build_flow):
    f = build_flow
    tid, a = _gate(f)
    _owns(f, tid, "other.py")
    _set(f, "UPDATE gate_rule SET mode = 'deny' WHERE project_id = 'demo' AND gate = 'merge'")
    _lead_approves(f, a)
    assert not _open_merge_gates(f) and f.task(tid)["status"] == "review"


def test_the_third_time_in_a_row_the_task_stops_and_the_lead_is_told(build_flow):
    f = build_flow
    tid, a = _gate(f)
    seen = [a]
    for owns in ("other.py", "add.py"):
        _owns(f, tid, owns)
        _lead_approves(f, seen[-1])
        seen.append(_reopened(f, *seen))
    _owns(f, tid, "other.py")
    _lead_approves(f, seen[-1])
    f.wait_task(tid, "stuck")
    assert not _open_merge_gates(f)
    f.until(lambda: [t for role, t in f.script.calls if role == "lead" and STOPPED in t], "the message to the lead")


def test_an_auto_rule_does_not_approve_a_gate_raised_again(build_flow):
    f = build_flow
    tid, a = _gate(f)
    _owns(f, tid, "add.py", "extra.py")  # nothing outside owns: only the mark keeps the rule off
    _set(f, "UPDATE gate_rule SET mode = 'auto' WHERE project_id = 'demo' AND gate = 'merge'")
    _lead_approves(f, a)
    assert _reopened(f, a)["mode"] == "lead"


@pytest.mark.parametrize("fact", ["dependency_files", "gates_changed", "config_changed", "mobile_checked"])
def test_what_only_a_person_approves_stays_so_on_a_gate_raised_again(fact):
    assert approvals.human_only("merge", {"reopened": True, "lead_may": True, fact: ["x"]})


def test_a_gate_raised_again_is_for_the_lead_only_when_marked():
    assert approvals.human_only("merge", {"reopened": True})
    assert not approvals.human_only("merge", {"reopened": True, "lead_may": True})
