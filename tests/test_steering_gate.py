"""A merge that changes files which steer the test run (test_setup) is the lead's decision in an autonomous project and
a person's in a supervised one: no auto rule and no earlier decision answers it."""

from pathlib import Path

import pytest

from moshpit import audit
from moshpit.flow import acceptance, po
from moshpit.flow.service import FlowService
from moshpit.gates import approvals
from moshpit.gates.autonomy import set_autonomy
from moshpit.gates.errors import GateError
from tests import task_helpers as tasks
from tests.conftest import run_git
from tests.autopilot_world import design_project
from tests.flow_env import builder, commit_in
from tests.test_acceptance import to_scenario_gate
from tests.test_acceptance_earlier import KEEPS, R1_TESTS, two_items  # noqa: F401 - the fixture
from tests.test_approvals import set_rules

SETUP = {"test_setup": ["conftest.py"]}


def _merge(conn, bus, payload=SETUP, **kw):
    return approvals.raise_gate(conn, bus, "demo", "merge", "Merge it", payload=dict(payload), **kw).approval


def _rule(conn, mode: str, autonomy: str):
    set_rules(conn, "demo", ("merge", mode, None, None), autonomy=autonomy)
    conn.commit()


@pytest.mark.parametrize("rule", ["auto", "lead", "human"])
@pytest.mark.parametrize("autonomy, mode", [("supervised", "human"), ("autonomous", "lead")])
def test_who_decides_a_merge_that_changes_the_test_setup(conn, repo, rule, autonomy, mode):
    bus = design_project(conn, repo, autonomy)
    _rule(conn, rule, autonomy)
    gate = _merge(conn, bus)
    assert (gate["status"], gate["mode"]) == ("open", mode)


def test_an_earlier_decision_does_not_answer_it(conn, repo):
    bus = design_project(conn, repo, "supervised")
    _rule(conn, "lead", "supervised")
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
    _rule(conn, "lead", "autonomous")  # a rule that names the lead stays one, so the mark is what returns it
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
    ("pytest", True), ("unittest", True),  # a link to a folder of that name
    ("src/pkg/__init__.py", False), ("__init__.py", False), ("tests/test_unittest.py", False),
    ("docs/unittest.py", False), ("tests/helpers.py", False)])
def test_which_files_steer_the_test_run(path, steers):
    assert bool(acceptance.STEERS_RE.fullmatch(path)) is steers


@pytest.mark.parametrize("settings, named", [("", ["conftest.py"]), ("acceptance: false\n", [])], ids=["on", "off"])
def test_setup_files_are_named_only_in_a_project_with_the_acceptance_flow(repo, settings, named):
    (repo / ".moshpit").mkdir()
    (repo / ".moshpit" / "project.yaml").write_text("name: Demo\n" + settings)
    main = run_git(repo, "rev-parse", "HEAD")
    run_git(repo, "switch", "-q", "-c", "work")
    commit_in(repo, {"conftest.py": "# new\n"}, "a setup file")
    head = run_git(repo, "rev-parse", "HEAD")
    assert FlowService._steers_tests({"repo_path": str(repo)}, main, head) == named


def test_an_old_setup_file_brought_back_through_a_second_merge_base_is_named(two_items, monkeypatch):  # noqa: F811
    f = two_items
    loose, strict = "# loose\n", "# strict\n"
    prompts = []

    async def brings_it_back(client, text, tools):
        if text.startswith("Task"):
            run_git(client.options.cwd, "merge", "-q", "--no-edit", "sibling")
            commit_in(client.options.cwd, {"conftest.py": loose, "add.py": KEEPS})
            f.git("merge", "-q", "--no-ff", "--no-edit", "sibling")  # two merge bases from here on
            await tools.done("implemented", [])

    async def reads(client, text, tools):
        prompts.append(text)
        outside = text.partition("outside the task's owns: ")[2].partition(". For each")[0]  # one finding each
        await tools.review_report("approve", "ok", [{"severity": "nit", "file": n, "text": "read"}
                                                    for n in outside.split(", ") if n])

    f.script.on["backend-dev"], f.script.on["reviewer"] = brings_it_back, reads
    f.ok(f.decide(to_scenario_gate(f)["id"]))
    commit_in(f.repo, {"conftest.py": loose}, "the old setup")
    f.git("checkout", "-qb", "sibling")
    f.git("checkout", "-q", "main")
    commit_in(f.repo, {"conftest.py": strict}, "the setup as it is now")
    f.git("checkout", "-q", "sibling")
    with monkeypatch.context() as m:  # newer than main's commit: git then compares with this merge base
        m.setenv("GIT_COMMITTER_DATE", "2099-01-01T00:00:00")
        commit_in(f.repo, {"notes.py": ""}, "sibling work")
    f.git("checkout", "-q", "main")
    f.ok(f.post("/tasks/T-2/assign"), 201)  # the tests of R-1, which the merge check of its code task takes in
    f.wait_task("T-2", "review")
    f.until(lambda: f.get("/tasks/T-2/checks").json()["reviews"], "review of T-2")
    f.ok(f.post("/tasks/T-1/assign"), 201)
    f.wait_task("T-1", "review")
    f.until(lambda: f.get("/tasks/T-1/checks").json()["reviews"], "review of T-1")
    assert "steer the test run from outside tests/acceptance: conftest.py" in prompts[-1]
    gate = f.ok(f.post("/tasks/T-1/merge-request"), 201)["approval"]
    assert gate["payload"]["test_setup"] == ["conftest.py"]
    with f.c.app.state.flow.conn() as c:  # what the gate says it changes is wrong now: the yes raises it again
        c.execute("UPDATE task SET owns = ? WHERE id = 'T-1'", ('["other.py"]',))
        c.commit()
    f.decide(gate["id"])
    again, = f.until(lambda: [g for g in f.approvals("merge") if g["id"] != gate["id"] and g["status"] == "open"],
                     "the gate raised again")
    assert again["payload"]["test_setup"] == ["conftest.py"]


def test_a_test_task_that_changes_the_setup_is_marked_too(two_items):  # noqa: F811
    f = two_items

    async def writes_tests_and_a_package(client, text, tools):
        if text.startswith("Task"):
            (Path(client.options.cwd) / "tests" / "acceptance" / "R-1").mkdir(parents=True)
            commit_in(client.options.cwd, {"tests/acceptance/R-1/test_add.py": R1_TESTS, "tests/__init__.py": ""})
            await tools.done("wrote the tests", [])

    async def reads(client, text, tools):
        await tools.review_report("approve", "ok", [{"severity": "nit", "file": "tests/__init__.py", "text": "read"}])

    f.script.on["test-agent"], f.script.on["reviewer"] = writes_tests_and_a_package, reads
    f.script.on["backend-dev"] = builder({"add.py": KEEPS})
    f.ok(f.decide(to_scenario_gate(f)["id"]))
    for tid in ("T-1", "T-2"):
        f.ok(f.post(f"/tasks/{tid}/assign"), 201)
        f.wait_task(tid, "review")
        f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], f"review of {tid}")
    f.ok(f.decide(f.ok(f.post("/tasks/T-1/merge-request"), 201)["approval"]["id"]))  # the code merges first
    f.wait_task("T-1", "done")
    assert f.ok(f.post("/tasks/T-2/merge-request"), 201)["approval"]["payload"]["test_setup"] == ["tests/__init__.py"]
