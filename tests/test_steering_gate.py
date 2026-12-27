"""A merge that changes files which steer the test run (test_setup) is the lead's decision in an autonomous project and
a person's in a supervised one: no auto rule and no earlier decision answers it."""

import pytest

from moshpit import audit
from moshpit.flow import acceptance, po
from moshpit.gates import approvals
from moshpit.gates.autonomy import set_autonomy
from moshpit.gates.errors import GateError
from moshpit.tasks import service as tasks
from tests.autopilot_world import design_project

SETUP = {"test_setup": ["conftest.py"]}


def _merge(conn, bus, payload=SETUP, **kw):
    return approvals.raise_gate(conn, bus, "demo", "merge", "Merge it", payload=dict(payload), **kw).approval


def _rule(conn, mode: str):
    conn.execute("UPDATE gate_rule SET mode = ? WHERE project_id = 'demo' AND gate = 'merge'", (mode,))
    conn.execute("INSERT INTO gate_rule (project_id, gate, mode) SELECT 'demo', 'merge', ? WHERE NOT EXISTS"
                 " (SELECT 1 FROM gate_rule WHERE project_id = 'demo' AND gate = 'merge')", (mode,))
    conn.commit()


@pytest.mark.parametrize("rule", ["auto", "lead", "human"])
@pytest.mark.parametrize("autonomy, mode", [("supervised", "human"), ("autonomous", "lead")])
def test_who_decides_a_merge_that_changes_the_test_setup(conn, repo, rule, autonomy, mode):
    bus = design_project(conn, repo, autonomy)
    _rule(conn, rule)
    gate = _merge(conn, bus)
    assert (gate["status"], gate["mode"]) == ("open", mode)


def test_an_earlier_decision_does_not_answer_it(conn, repo):
    bus = design_project(conn, repo, "supervised")
    _rule(conn, "lead")
    tid = tasks.create_task(conn, "demo", "the covered task", actor_id="t")
    p = dict(conn.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
    d = po.add(conn, p, f"Merge {tid}?", "Yes", kind="gate", by="human", covers=f"merge {tid}")
    audit.record(conn, "demo", "recorded decision", "decision", d["id"], {"covers": d["covers"]},
                 actor_type="human", actor_id="po")
    conn.commit()
    plain = _merge(conn, bus, {}, task_id=tid)
    assert plain["payload"]["covered_by"] == d["id"]  # the decision does answer a plain merge of this task
    gate = _merge(conn, bus, task_id=tid)
    assert gate["status"] == "open" and "covered_by" not in gate["payload"]


def test_an_open_one_goes_back_to_the_person_when_the_project_becomes_supervised(conn, repo):
    bus = design_project(conn, repo)
    gate = _merge(conn, bus)
    set_autonomy(conn, bus, "demo", "supervised", actor_id="alex")
    assert approvals.get(conn, "demo", gate["id"])["mode"] == "human"
    lead = conn.execute("SELECT a.id FROM agent a JOIN project p ON p.id = a.project_id AND p.lead_role = a.role_id"
                        " WHERE a.project_id = 'demo'").fetchone()[0]
    with pytest.raises(GateError) as e:
        approvals.decide(conn, bus, "demo", gate["id"], "approve", decider_kind="lead", decider_id=lead, note="ok")
    assert e.value.code == "HUMAN_ONLY"
    set_autonomy(conn, bus, "demo", "autonomous", actor_id="alex")
    assert approvals.get(conn, "demo", gate["id"])["mode"] == "lead"


def test_with_a_change_only_a_person_approves_it_is_the_persons():
    assert approvals.human_only("merge", SETUP | {"dependency_files": ["package.json"]}, autonomous=True)


@pytest.mark.parametrize("path, steers", [
    ("conftest.py", True), ("tests/conftest.py", True), ("tests/__init__.py", True), ("pyproject.toml", True),
    ("pytest.py", True), ("unittest.py", True), ("unittest/__init__.py", True), ("unittest/__main__.py", True),
    ("src/pkg/__init__.py", False), ("__init__.py", False), ("tests/test_unittest.py", False),
    ("docs/unittest.py", False), ("tests/helpers.py", False)])
def test_which_files_steer_the_test_run(path, steers):
    assert bool(acceptance.STEERS_RE.fullmatch(path)) is steers
