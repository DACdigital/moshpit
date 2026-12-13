"""MOSH-79: outcome review. Scenarios after the spec, a test task after the scenarios, evidence at the merge check.
No browser: the acceptance command is a small script that writes JUnit results and dummy evidence files."""

import json
from pathlib import Path

import pytest

from moshpit import db
from moshpit.flow import acceptance
from tests.flow_env import GOOD_ADD, PLAN, builder, commit_in, make_api

RUNNER = '''import json, pathlib, sys
item, results, evidence = sys.argv[1:4]
outcomes = json.loads(pathlib.Path(f"tests/acceptance/{item}/outcomes.json").read_text())
cases, rc = [], 0
for sid, outcome in outcomes.items():
    name = f"test_{sid.lower()}_checks"
    d = pathlib.Path(evidence) / f"tests-acceptance-{item}-test-{sid.lower()}-chromium"
    d.mkdir(parents=True)
    (d / "test-finished-1.png").write_bytes(b"png")
    (d / "video.webm").write_bytes(b"webm")
    (d / "trace.zip").write_bytes(b"zip")
    if outcome == "fail":
        rc = 1
        cases.append(f'<testcase name="{name}"><failure message="expected 3, got 1"/></testcase>')
    else:
        cases.append(f'<testcase name="{name}"/>')
pathlib.Path(results).write_text("<testsuite>" + "".join(cases) + "</testsuite>")
sys.exit(rc)
'''
S1 = {"id": "S1", "title": "Add two numbers", "covers": [1], "given": "a calculator", "when": "I add 1 and 2",
      "then": "I see 3"}
S2 = {"id": "S2", "title": "Add zeros", "covers": [2], "given": "a calculator", "when": "I add 0 and 0",
      "then": "I see 0"}


@pytest.fixture
def acc(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch, acceptance=True,
                         acceptance_command="python3 fake_accept.py {item} {results} {evidence}")
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.sign_discovery()
        f.approve_design()
        commit_in(repo, {"fake_accept.py": RUNNER, "add.py": GOOD_ADD}, "runner")
        f.po_calls, f.po_errors = [], []

        async def po(client, text, tools):
            f.po_calls.append(text)
            try:
                await tools.scenarios_write("R-1", f.scenarios, f.note)
            except Exception as e:  # the tool refused: the real agent sees the same text
                f.po_errors.append(str(e))
        f.scenarios, f.note = [S1, S2], None
        f.script.on["po-agent"] = po
        yield f


def scenario_gates(f, status="open"):
    return [a for a in f.approvals("spec", status) if a["payload"].get("kind") == "scenarios"]


def to_scenario_gate(f):
    f.plan_and_approve_specs()
    return f.until(lambda: scenario_gates(f), "scenarios gate")[0]


def writes_tests(outcomes):
    async def fn(client, text, tools):
        if text.startswith("Task"):
            d = Path(client.options.cwd) / "tests" / "acceptance" / "R-1"
            d.mkdir(parents=True)
            commit_in(client.options.cwd, {"tests/acceptance/R-1/outcomes.json": json.dumps(outcomes)})
            await tools.done("wrote the tests", [])
    return fn


async def approve_all(client, text, tools):
    await tools.review_report("approve", "ok", [])


def build_and_test(f, outcomes=None):
    """Scenarios approved, builder T-1 in review (merge refused), test task T-2 merged. Returns the builder id."""
    f.script.on["reviewer"] = approve_all
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD + "# built\n"})
    f.script.on["test-agent"] = writes_tests(outcomes or {"S1": "pass", "S2": "pass"})
    f.ok(f.decide(to_scenario_gate(f)["id"]))
    f.ok(f.post("/tasks/T-1/assign"), 201)
    f.wait_task("T-1", "review")
    f.until(lambda: f.get("/tasks/T-1/checks").json()["reviews"], "review of T-1")
    r = f.post("/tasks/T-1/merge-request")
    assert r.status_code == 409 and r.json()["error"]["code"] == "ACCEPTANCE_PENDING"
    assert "acceptance tests not written yet" in r.json()["error"]["message"]
    f.ok(f.post("/tasks/T-2/assign"), 201)
    f.wait_task("T-2", "review")
    f.until(lambda: f.get("/tasks/T-2/checks").json()["reviews"], "review of T-2")
    gate = f.ok(f.post("/tasks/T-2/merge-request"), 201)["approval"]
    assert f.ok(f.decide(gate["id"]))["effects"]["merge"]["outcome"] == "merged"
    assert (f.repo / "tests/acceptance/R-1/outcomes.json").exists()
    return "T-1"


# scenarios ---------------------------------------------------------------------------------------

def test_the_scenarios_gate_comes_after_the_spec_is_approved(acc):
    f = acc
    gate = to_scenario_gate(f)
    p = gate["payload"]
    assert gate["gate"] == "spec" and gate["task_id"] is None
    assert p["kind"] == "scenarios" and p["item_id"] == "R-1" and p["path"] == ".moshpit/scenarios/R-1.md"
    assert p["uncovered"] == [] and p["no_criteria"] is False
    text = (f.repo / p["path"]).read_text()
    assert "## S1: Add two numbers" in text and "Covers criteria: 2" in text and "- Given a calculator" in text
    assert f.git("log", "-1", "--format=%s") == "Write acceptance scenarios for R-1"
    view = f.get("/acceptance/items/R-1").json()
    assert view["status"] == "review" and [s["status"] for s in view["scenarios"]] == ["not-run", "not-run"]
    assert f.task("T-1")["status"] == "ready"                         # the builder does not wait for the scenarios


def test_criteria_without_a_scenario_are_flagged(acc):
    f = acc
    f.scenarios = [S1]
    gate = to_scenario_gate(f)
    assert gate["payload"]["uncovered"] == [2]
    assert "Criteria with no scenario: 2" in (f.repo / gate["payload"]["path"]).read_text()
    assert f.get("/acceptance/items/R-1").json()["uncovered"] == [2]


def test_a_scenario_cannot_cover_a_criterion_the_spec_lacks(acc):
    f = acc
    f.scenarios = [dict(S1, covers=[7])]
    f.plan_and_approve_specs()
    f.until(lambda: f.po_errors, "the tool refused")
    assert "does not have" in f.po_errors[0]
    assert scenario_gates(f) == [] and f.get("/acceptance/items/R-1").json()["status"] == "writing"


def test_a_spec_without_criteria_is_said_so_not_invented(acc):
    f = acc
    f.scenarios, f.note = [], "The spec has no acceptance criteria."

    async def planner(client, text, tools):
        await tools.plan_write(PLAN)
    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    ids = f.until(lambda: [a["id"] for a in f.approvals("spec")], "spec gates")
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE spec SET body = 'Context only.' WHERE item_id = 'R-1'")
        c.commit()
    for aid in ids:
        f.ok(f.decide(aid))
    gate = f.until(lambda: scenario_gates(f), "scenarios gate")[0]
    assert gate["payload"]["no_criteria"] is True and gate["payload"]["note"].startswith("The spec has no")
    f.ok(f.decide(gate["id"]))
    assert [t["role_id"] for t in f.get("/tasks").json()["items"]] == ["backend-dev"]   # no test task
    with f.c.app.state.flow.conn() as c:
        assert acceptance.merge_wait(c, f.c.app.state.flow.project(c, "demo"), dict(role_id="backend-dev", item_id="R-1")) is None


def test_a_rejected_set_goes_back_to_the_po_agent_not_the_planner(acc):
    f = acc
    gate = to_scenario_gate(f)
    planner_calls = [c for c in f.script.calls if c[0] == "planner"]
    f.ok(f.decide(gate["id"], "reject", note="S2 should use a negative sum"))
    f.until(lambda: len(f.po_calls) == 2, "second po-agent run")
    assert "S2 should use a negative sum" in f.po_calls[1] and "## S1: Add two numbers" in f.po_calls[1]
    assert [c for c in f.script.calls if c[0] == "planner"] == planner_calls
    second = f.until(lambda: scenario_gates(f), "gate again")[0]
    assert second["id"] != gate["id"] and second["payload"]["path"] == gate["payload"]["path"]
    assert f.task("T-1")["status"] == "ready"


def test_approving_the_scenarios_creates_the_test_agent_task(acc):
    f = acc
    d = f.ok(f.decide(to_scenario_gate(f)["id"]))
    assert d["effects"]["test_task"] == "T-2"
    t = f.task("T-2")
    assert t["role_id"] == "test-agent" and t["status"] == "ready" and t["item_id"] == "R-1"
    assert json.loads(t["owns"]) == ["tests/acceptance/R-1"]
    assert ".moshpit/scenarios/R-1.md" in t["description"] and "S1, S2" in t["description"]
    assert f.get("/acceptance/items/R-1").json()["test_task_id"] == "T-2"


def test_a_project_without_the_new_roles_skips_the_flow(acc):
    f = acc
    with f.c.app.state.flow.conn() as c:
        c.execute("DELETE FROM agent WHERE role_id = 'po-agent'")
        c.execute("DELETE FROM role WHERE id = 'po-agent'")
        c.commit()
    f.plan_and_approve_specs()
    f.until(lambda: f.get("/acceptance/items/R-1").json()["status"] == "skipped", "skipped")
    assert f.task("T-1")["status"] == "ready" and not scenario_gates(f)
    acts = [a["action"] for a in f.get("/audit", params={"limit": 200}).json()["items"]]
    assert "acceptance flow skipped" in acts


# scope guard -------------------------------------------------------------------------------------

def test_a_builder_touching_scenarios_or_acceptance_tests_is_blocked_at_merge(acc):
    f = acc
    f.scenarios, f.note = [], "No criteria."   # approved with no test task: the merge does not wait

    async def reviewer(client, text, tools):  # each file outside the task's owns needs its own finding
        await tools.review_report("approve", "ok", [{"severity": "advisory", "file": x, "text": "outside owns"}
                                                    for x in (".moshpit/scenarios/R-1.md", "tests/acceptance/x.py")])
    f.script.on["reviewer"] = reviewer

    async def planner(client, text, tools):
        await tools.plan_write(PLAN)
    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    ids = f.until(lambda: [a["id"] for a in f.approvals("spec")], "spec gates")
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE spec SET body = 'Context only.' WHERE item_id = 'R-1'")
        c.commit()
    for aid in ids:
        f.ok(f.decide(aid))
    f.ok(f.decide(f.until(lambda: scenario_gates(f), "gate")[0]["id"]))
    f.script.on["backend-dev"] = _builder_with_dirs()
    f.ok(f.post("/tasks/T-1/assign"), 201)
    f.wait_task("T-1", "review")
    f.until(lambda: f.get("/tasks/T-1/checks").json()["reviews"], "review")
    r = f.post("/tasks/T-1/merge-request")
    err = r.json()["error"]
    assert r.status_code == 409 and err["code"] == "MERGE_HYGIENE"
    assert ".moshpit/scenarios/R-1.md" in err["message"] and "tests/acceptance/x.py" in err["message"]


def _builder_with_dirs():
    async def fn(client, text, tools):
        if text.startswith("Task"):
            cwd = Path(client.options.cwd)
            (cwd / ".moshpit" / "scenarios").mkdir(parents=True, exist_ok=True)
            (cwd / "tests" / "acceptance").mkdir(parents=True, exist_ok=True)
            commit_in(cwd, {"add.py": GOOD_ADD + "# x\n", ".moshpit/scenarios/R-1.md": "mine\n",
                            "tests/acceptance/x.py": "assert True\n"})
            await tools.done("implemented", [])
    return fn


# merge check, evidence ---------------------------------------------------------------------------

def test_the_merge_waits_for_the_tests_then_passes_with_evidence(acc):
    f = acc
    tid = build_and_test(f)
    gate = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert gate["gate"] == "merge"
    view = f.get("/acceptance/items/R-1").json()
    assert view["totals"] == {"pass": 2, "fail": 0, "not_run": 0} and view["test_task_status"] == "done"
    s1 = view["scenarios"][0]
    assert s1["status"] == "pass" and s1["task_id"] == "T-1"
    assert [len(s1["evidence"][k]) for k in ("screenshot", "video", "trace")] == [1, 1, 1]
    shot = f.c.get(s1["evidence"]["screenshot"][0])
    assert shot.status_code == 200 and shot.content == b"png"
    assert f.c.get(s1["evidence"]["screenshot"][0].replace("test-finished-1", "nope")).status_code == 404
    assert f.c.get(s1["evidence"]["screenshot"][0].rsplit("/", 1)[0] + "/result.json").status_code == 404
    assert f.c.get(f"/v1/projects/demo/evidence/R-1/S1/..%2F..%2F{s1['run']}/x").status_code in (404, 422)
    listing = f.get("/acceptance").json()
    assert listing["enabled"] is True and listing["items"][0]["totals"]["pass"] == 2
    t = f.get(f"/acceptance/tasks/{tid}").json()
    assert t["task"]["id"] == tid and t["done_summary"] == "implemented" and t["scenarios"][0]["status"] == "pass"
    other = f.get("/acceptance/tasks/T-2").json()                       # no run was made for the test task
    assert [s["status"] for s in other["scenarios"]] == ["not-run", "not-run"]


def test_a_failing_scenario_fails_the_merge_check(acc):
    f = acc
    tid = build_and_test(f, {"S1": "pass", "S2": "fail"})
    r = f.post(f"/tasks/{tid}/merge-request")
    err = r.json()["error"]
    assert r.status_code == 409 and err["code"] == "MERGE_CHECK"
    assert "acceptance scenarios fail" in err["message"] and "S2: expected 3, got 1" in err["message"]
    assert not f.approvals("merge")
    view = f.get(f"/acceptance/tasks/{tid}").json()
    assert [s["status"] for s in view["scenarios"]] == ["pass", "fail"] and view["totals"]["fail"] == 1
    assert view["scenarios"][1]["message"] == "expected 3, got 1"


def test_only_the_latest_run_and_failing_runs_keep_their_evidence(acc):
    f = acc
    tid = build_and_test(f, {"S1": "pass", "S2": "fail"})
    for _ in range(2):
        assert f.post(f"/tasks/{tid}/merge-request").status_code == 409     # two failing S2 runs
    commit_in(f.repo, {"tests/acceptance/R-1/outcomes.json": json.dumps({"S1": "pass", "S2": "pass"})}, "fix")
    f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)
    root = Path(f.c.app.state.runs.data_dir) / "evidence" / "demo" / "R-1"
    s1 = [p.name for p in (root / "S1").iterdir()]
    s2 = {p.name: json.loads((p / "result.json").read_text())["outcome"] for p in (root / "S2").iterdir()}
    assert len(s1) == 1                                                     # S1 never failed: only the newest run
    assert sorted(s2.values()) == ["fail", "fail", "pass"]
    assert list(root.glob("_run-*")) == []


def test_prune_keeps_the_newest_and_the_failures(tmp_path):
    for name, outcome in [("a", "pass"), ("b", "fail"), ("c", "pass"), ("d", "pass")]:
        (tmp_path / "S1" / name).mkdir(parents=True)
        (tmp_path / "S1" / name / "result.json").write_text(json.dumps({"outcome": outcome}))
    acceptance.prune(tmp_path / "S1")
    assert sorted(p.name for p in (tmp_path / "S1").iterdir()) == ["b", "d"]


def test_scenario_names_match_whole_ids():
    assert acceptance.matches("S1", "test_s1_adds") and acceptance.matches("S1", "test_s1[chromium]")
    assert not acceptance.matches("S1", "test_s10_adds") and not acceptance.matches("S1", "test_s11")
    assert acceptance.matches("S2", "tests-R-1-test-s2-chromium/trace.zip")


def test_settings_default_on_and_off_by_project(tmp_path):
    (tmp_path / ".moshpit").mkdir()
    proj = {"repo_path": str(tmp_path)}
    assert acceptance.settings(proj)["on"] is True and "{item}" in acceptance.settings(proj)["command"]
    (tmp_path / ".moshpit" / "project.yaml").write_text("acceptance: false\nacceptance_command: x {item}\n")
    assert acceptance.settings(proj) == {"on": False, "command": "x {item}"}
