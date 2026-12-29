"""Outcome review. Scenarios after the spec, a test task after the scenarios, evidence at the merge check.
No browser: the acceptance command is a small script that writes JUnit results and dummy evidence files."""

import json
from pathlib import Path

import pytest

from moshpit.flow import acceptance, service
from tests.conftest import run_git
from tests.flow_env import GOOD_ADD, PLAN, builder, commit_in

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
def acc(build_api, repo):
    client, f = build_api(acceptance=True, acceptance_command="python3 fake_accept.py {item} {results} {evidence}")
    with client:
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


def waive(f, body):
    """As the button in moshpit's own UI: only a person may waive."""
    return f.c.post(f"{f.p}/acceptance/items/R-1/waive", json=body,
                    headers={"Host": "127.0.0.1", "Sec-Fetch-Site": "same-origin"})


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
    """Scenarios approved, builder T-1 in review (merge refused), test task T-2 on main, as in a project where the
    tests were merged before they went after the code. Returns the builder id."""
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
    merge_tests_by_hand(f)
    return "T-1"


def merge_tests_by_hand(f):
    """The reviewed branch of test task T-2 is merged by hand: the merge gate keeps it for after the code."""
    f.git("merge", "-q", "--no-ff", "--no-edit", "task/T-2")
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET status = 'done' WHERE id = 'T-2'")
        c.commit()
    assert (f.repo / "tests/acceptance/R-1/outcomes.json").exists()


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
    assert [(x["given"], x["when"], x["then"]) for x in p["scenarios"]][0] == ("a calculator", "I add 1 and 2", "I see 3")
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
        assert acceptance.merge_wait(c, f.c.app.state.flow.project(c, "demo"), dict(id="T-1", role_id="backend-dev", item_id="R-1")) is None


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


def test_a_damaged_scenario_file_falls_back_like_a_missing_one(acc, caplog):
    f = acc
    gate = to_scenario_gate(f)
    scenarios = f.repo / ".moshpit" / "scenarios" / "R-1.md"
    assert scenarios.is_file() and "## S1: Add two numbers" in scenarios.read_text()
    scenarios.write_bytes(b"api_key: hunter2 \xff\xfe")
    with caplog.at_level("WARNING"):
        f.ok(f.decide(gate["id"], "reject", note="Use a negative sum in S2"))
        f.until(lambda: len(f.po_calls) == 2, "second po-agent run")
    second = f.po_calls[1]
    assert "Use a negative sum in S2" in second                  # the note still arrives
    assert "Your last version" not in second                     # the damaged file is not the previous text, as if missing
    assert "hunter2" not in second
    warned = [r.getMessage() for r in caplog.records if "not used in the prompt" in r.getMessage()]
    assert len(warned) == 1                                      # one warning, not a crash and not a silent skip
    assert "R-1.md cannot be read" in warned[0]
    assert str(f.repo) not in warned[0] and "hunter2" not in warned[0]


def test_approving_the_scenarios_creates_the_test_agent_task(acc):
    f = acc
    d = f.ok(f.decide(to_scenario_gate(f)["id"]))
    assert d["effects"]["test_task"] == "T-2"
    t = f.task("T-2")
    assert t["role_id"] == "test-agent" and t["status"] == "ready" and t["item_id"] == "R-1"
    assert json.loads(t["owns"]) == ["tests/acceptance/R-1"]
    assert ".moshpit/scenarios/R-1.md" in t["description"] and "S1, S2" in t["description"]
    assert f.get("/acceptance/items/R-1").json()["test_task_id"] == "T-2"


def test_the_list_says_which_task_writes_the_tests_and_how_far_it_is(acc):
    """The Outcomes list shows "Tests written" or "the test agent writes the tests (T-n)" from these two."""
    f = acc
    f.ok(f.decide(to_scenario_gate(f)["id"]))
    [item] = f.get("/acceptance").json()["items"]
    assert (item["test_task_id"], item["test_task_status"]) == ("T-2", "ready")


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
    acceptance.prune(tmp_path, ("S1",))
    assert sorted(p.name for p in (tmp_path / "S1").iterdir()) == ["b", "d"]


def test_scenario_names_match_whole_ids():
    assert acceptance.matches("S1", "test_s1_adds") and acceptance.matches("S1", "test_s1[chromium]")
    assert not acceptance.matches("S1", "test_s10_adds") and not acceptance.matches("S1", "test_s11")
    assert acceptance.matches("S2", "tests-R-1-test-s2-chromium/trace.zip")


def test_settings_default_on_and_off_by_project(tmp_path):
    (tmp_path / ".moshpit").mkdir()
    proj = {"repo_path": str(tmp_path)}
    assert acceptance.settings(proj)["on"] is True and acceptance.settings(proj)["offers_command"] is False
    (tmp_path / ".moshpit" / "project.yaml").write_text("acceptance: false\nacceptance_command: x {item}\n")
    assert acceptance.settings(proj) == {"on": False, "offers_command": True, "viewports": ["phone", "desktop"]}


# review ---------------------------------------------------------------------------------

def test_the_scope_guard_sees_renames_and_odd_names(repo):
    run_git(repo, "checkout", "-q", "-b", "base0")
    (repo / "tests" / "acceptance" / "R-1").mkdir(parents=True)
    (repo / "tests/acceptance/R-1/test_s1.py").write_text("x = 1\n" * 20)
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "tests")
    run_git(repo, "checkout", "-q", "-b", "mover")
    (repo / "moved").mkdir()
    run_git(repo, "mv", "tests/acceptance/R-1/test_s1.py", "moved/test_s1.py")
    (repo / "tests/acceptance/R-1/tést-ü.py").write_text("y\n")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "move")
    found = acceptance.protected_files(str(repo), "base0", "mover")
    assert sorted(found) == ["tests/acceptance/R-1/test_s1.py", "tests/acceptance/R-1/tést-ü.py"]


def test_evidence_urls_are_checked_in_every_segment(acc, tmp_path):
    f = acc
    root = Path(f.c.app.state.runs.data_dir) / "evidence" / "demo" / "R-1" / "S1" / "run1"
    root.mkdir(parents=True)
    (root / "a.png").write_bytes(b"png")
    (root.parent.parent.parent / "secret.txt").write_text("secret")
    (root / "link.png").symlink_to(root.parent.parent.parent / "secret.txt")
    base = "/v1/projects/demo/evidence"
    assert f.c.get(f"{base}/R-1/S1/run1/a.png").content == b"png"
    for url in (f"{base}/R-1/S1/run1/link.png", f"{base}/R-1/S1/run1/..%2F..%2F..%2Fsecret.txt",
                f"{base}/R-1/S1/run1/..", f"{base}/..%2FR-1/S1/run1/a.png", f"{base}/R-1/..%2FS1/run1/a.png",
                f"{base}/R-1/S1/..%2Frun1/a.png", f"{base}/R-1/S1/run1/%2e%2e", f"{base}/R-1/S1/run1/a%5C.png",
                f"{base}/R-1/S1/run1/result.json"):
        assert f.c.get(url).status_code == 404, url
    with pytest.raises(acceptance.GateError):
        acceptance.evidence_file(f.c.app.state.runs.data_dir, "demo", "..", "S1", "run1", "a.png")
    with pytest.raises(acceptance.GateError):
        acceptance.evidence_file(f.c.app.state.runs.data_dir, "demo", "R-1", "S1", "run1", "../a.png")


def test_a_po_agent_that_ended_without_scenarios_is_restarted(acc):
    f = acc
    runs = []

    async def po(client, text, tools):
        runs.append(text)
        if len(runs) >= 2:
            await tools.scenarios_write("R-1", f.scenarios, None)
        else:
            await tools.done("could not write them", [])
    f.script.on["po-agent"] = po
    f.plan_and_approve_specs()
    f.until(lambda: len(runs) == 1, "first run")
    def idle():
        with f.c.app.state.flow.conn() as c:
            return not f.c.app.state.flow._po_busy(c, "demo")
    f.until(idle, "run ended")
    f.c.portal.call(f.c.app.state.flow.acceptance_step, "demo")
    assert f.until(lambda: scenario_gates(f), "gate after the restart") and len(runs) == 2
    assert "restarted po-agent" in [a["action"] for a in f.get("/audit", params={"limit": 200}).json()["items"]]


def test_waive_needs_a_note_records_a_decision_and_lets_the_builder_go(acc):
    f = acc
    flow = f.c.app.state.flow
    flow.auto_merge_request = True
    asked = []

    async def fake(pid, tid):
        asked.append(tid)
    flow._auto_merge_request = fake
    f.script.on["reviewer"] = approve_all
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD + "# built\n"})
    f.ok(f.decide(to_scenario_gate(f)["id"]))
    f.ok(f.post("/tasks/T-1/assign"), 201)
    f.wait_task("T-1", "review")
    f.until(lambda: f.get("/tasks/T-1/checks").json()["reviews"], "review")
    f.ok(f.post("/tasks/T-2/transition", {"to": "cancelled"}))
    r = f.post("/tasks/T-1/merge-request")
    msg = r.json()["error"]["message"]
    assert r.json()["error"]["code"] == "ACCEPTANCE_PENDING" and "cancelled" in msg and "without the check" in msg
    assert waive(f, {"note": ""}).status_code == 422
    asked.clear()
    out = f.ok(waive(f, {"note": "no browser here"}), 201)
    assert out["status"] == "waived"
    f.until(lambda: asked == ["T-1"], "waiting builder released")
    assert f.get("/acceptance/items/R-1").json()["status"] == "waived"
    decisions = f.get("/decisions").json()
    assert any("Acceptance waived for R-1: no browser here" in d["question"] for d in decisions["items"] if "items" in decisions) \
        or "Acceptance waived for R-1: no browser here" in json.dumps(decisions)
    assert waive(f, {"note": "again"}).status_code == 409
    gate = f.ok(f.post("/tasks/T-1/merge-request"), 201)["approval"]      # the wait is gone and no acceptance runs
    assert gate["gate"] == "merge"


def test_a_builder_released_in_a_paused_project_asks_for_the_merge_after_the_resume(acc):
    f = acc
    flow = f.c.app.state.flow
    flow.auto_merge_request = True
    f.script.on["reviewer"] = approve_all
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD + "# built\n"})
    f.ok(f.decide(to_scenario_gate(f)["id"]))
    f.ok(f.post("/tasks/T-1/assign"), 201)
    f.wait_task("T-1", "review")
    f.until(lambda: f.get("/tasks/T-1/checks").json()["reviews"], "review")
    f.ok(f.post("/tasks/T-2/transition", {"to": "cancelled"}))

    def gates():
        return [a["task_id"] for a in f.approvals("merge")]

    f.ok(f.post("/build/dispatcher/pause", {"reason": "hold on"}))
    f.ok(waive(f, {"note": "no browser here"}), 201)  # the person's answer lets the builder go
    f.until(lambda: not flow.background, "what the answer started to end")
    assert gates() == []
    f.ok(f.post("/build/dispatcher/resume", {"reason": "go on"}))
    f.until(lambda: gates() == ["T-1"], "the merge gate")


def test_the_waiting_builders_are_released_when_the_tests_are_merged_or_not_needed(acc):
    f = acc
    flow = f.c.app.state.flow
    build_and_test(f)
    with flow.conn() as c:  # back to before the merge of the tests, with the code on main
        c.execute("UPDATE task SET status = 'review' WHERE id = 'T-2'")
        c.execute("UPDATE task SET status = 'done' WHERE id = 'T-1'")
        c.commit()
    f.git("reset", "-q", "--hard", "HEAD~1")
    gate = f.ok(f.post("/tasks/T-2/merge-request"), 201)["approval"]
    with flow.conn() as c:  # a code task added while the gate of the tests is open
        c.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, role_id, branch, created_by,"
                  " created_at, status) VALUES ('demo','T-9','u9','R-1','build','other','backend-dev','task/T-9','x','now','review')")
        c.commit()
    asked = []

    async def fake(pid, tid):
        asked.append(tid)
    flow.auto_merge_request = True
    flow._auto_merge_request = fake
    assert f.ok(f.decide(gate["id"]))["effects"]["merge"]["outcome"] == "merged"
    f.until(lambda: "T-9" in asked, "released after the tests were merged")


def test_done_tests_that_are_missing_from_the_merged_tree_fail_the_check(acc):
    f = acc
    tid = build_and_test(f)
    run_git(f.repo, "rm", "-q", "-r", "tests/acceptance/R-1")
    run_git(f.repo, "commit", "-q", "-m", "lose the tests")
    err = f.post(f"/tasks/{tid}/merge-request").json()["error"]
    assert err["code"] == "MERGE_CHECK" and "not in the merged tree" in err["message"]


def test_an_item_runs_acceptance_on_its_last_unfinished_task_only(acc):
    f = acc
    build_and_test(f)
    flow = f.c.app.state.flow
    with flow.conn() as c:
        p, t = flow.project(c, "demo"), dict(c.execute("SELECT * FROM task WHERE id = 'T-1'").fetchone())
        c.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, role_id, branch, created_by,"
                  " created_at, status) VALUES ('demo','T-9','u9','R-1','build','other','backend-dev','task/T-9','x','now','building')")
        assert acceptance.should_run(c, p, t) is None                    # T-9 is unfinished: it runs acceptance later
        c.execute("UPDATE task SET status = 'review' WHERE id = 'T-9'")
        assert acceptance.should_run(c, p, t)["extra"] == ["task/T-9"]   # finished: checked together
        c.execute("UPDATE task SET status = 'cancelled' WHERE id = 'T-9'")
        assert acceptance.should_run(c, p, t)["extra"] == []
        c.rollback()


def test_old_projects_do_not_hold_finished_builders(acc):
    f = acc
    flow = f.c.app.state.flow
    with flow.conn() as c:
        for item, status in (("R-8", "done"), ("R-9", "review")):
            c.execute("INSERT INTO spec (project_id, item_id, body, status) VALUES ('demo', ?, '1. x', 'approved')", (item,))
            c.execute("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, role_id, branch, created_by,"
                      " created_at, status) VALUES ('demo',?,?,?,'build','t','backend-dev','b','x','now',?)",
                      (f"T-{item[-1]}0", f"u{item}", item, status))
        assert acceptance.items_to_start(c, "demo") == ["R-9"]
        acceptance.claim(c, "demo", "R-9")
        t = dict(c.execute("SELECT * FROM task WHERE id = 'T-90'").fetchone())
        assert acceptance.get_set(c, "demo", "R-9")["exempt"] == ["T-90"]
        c.execute("UPDATE scenario_set SET status = 'approved', test_task_id = 'T-77' WHERE item_id = 'R-9'")
        assert acceptance.merge_wait(c, flow.project(c, "demo"), t) is None   # in review before the set: not held
        c.rollback()


def test_a_timeout_kills_the_whole_process_group_and_does_not_wait_for_pipes():
    import threading

    from tests.waiting import until
    out: dict = {}
    # the sleeps outlast the wait below by far: a run that waited for them would not be done in time
    t = threading.Thread(target=lambda: out.update(r=acceptance._run_group(["sh", "-c", "sleep 300 & sleep 300"], ".", {}, 1)),
                         daemon=True)
    t.start()
    until(lambda: "r" in out, "the timed-out group returned without waiting for its pipes")
    code, text = out["r"]
    assert code is None and "timed out" in text


def test_symlinked_evidence_is_not_copied(tmp_path):
    wt, data = tmp_path / "wt", tmp_path / "data"
    wt.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("s")
    cmd = ["python3", "-c", "import sys, os; print(sys.argv[1]); d = sys.argv[2] + '/test-s1'; os.makedirs(d); "
           "os.symlink(sys.argv[3], d + '/shot.png'); open(d + '/ok.png', 'w').write('x'); "
           "open(sys.argv[4], 'w').write('<testsuite><testcase name=\"test_s1\"/></testsuite>')",
           "{item}", "{evidence}", str(secret), "{results}"]
    spec = {"item": "R-1", "command": cmd, "pid": "demo", "scenarios": [{"id": "S1"}]}
    out = acceptance.run({}, spec, wt, data, task_id="T-1", commit=None, timeout=20)
    assert out["ok"] and "R-1" in out["log_tail"]
    kept = sorted(p.name for p in (data / "evidence" / "demo" / "R-1" / "S1").glob("*/*") if p.name != "result.json")
    assert kept == ["ok.png"]


def test_prune_keeps_five_failures_and_runs_in_progress(tmp_path):
    d = tmp_path / "S1"
    for i in range(8):
        (d / f"f{i}").mkdir(parents=True)
        (d / f"f{i}" / "result.json").write_text(json.dumps({"outcome": "fail"}))
    (d / "zlast").mkdir()
    (d / "zlast" / "result.json").write_text(json.dumps({"outcome": "pass"}))
    (d / "zrunning").mkdir()                                   # no result yet, just made: a run in progress
    acceptance.prune(tmp_path, ("S1",))
    assert sorted(p.name for p in d.iterdir()) == ["f3", "f4", "f5", "f6", "f7", "zlast", "zrunning"]


def test_scenario_limits_and_whole_token_names():
    ok = {"id": "S1", "title": "t", "covers": [1], "given": "g", "when": "w", "then": "t"}
    for bad in ([ok] * 41, [dict(ok, title="x" * 201)], [dict(ok, then="x" * 2001)]):
        with pytest.raises(acceptance.GateError):
            acceptance.clean_scenarios(bad, [1])
    assert acceptance.clean_scenarios([ok], [1])[0]["given"] == "g"
    assert acceptance.matches("A", "test_a_cart") and not acceptance.matches("A", "test_add_item")
    assert not acceptance.matches("A", "scenario_a")


def test_evidence_urls_are_encoded_by_the_api(tmp_path):
    d = tmp_path / "evidence" / "demo" / "R-1" / "S1" / "run1"
    d.mkdir(parents=True)
    (d / "result.json").write_text(json.dumps({"outcome": "pass", "message": "", "task_id": "T-1", "ran_at": "x"}))
    (d / "my shot#1.png").write_bytes(b"p")
    v = acceptance.scenario_view(tmp_path, "demo", "R-1", {"id": "S1"})
    assert v["evidence"]["screenshot"] == ["/v1/projects/demo/evidence/R-1/S1/run1/my%20shot%231.png"]


def test_a_restart_after_a_reject_keeps_the_note_and_no_second_run_starts_while_sending(acc):
    f = acc
    runs = []

    async def po(client, text, tools):
        runs.append(text)
        if len(runs) == 1 or len(runs) >= 3:
            await tools.scenarios_write("R-1", f.scenarios, None)
        else:
            await tools.done("ran out of time", [])   # the run after the reject ends without writing
    f.script.on["po-agent"] = po
    f.plan_and_approve_specs()
    gate = f.until(lambda: scenario_gates(f), "first gate")[0]
    flow = f.c.app.state.flow
    flow._po_sending.add(("demo", "R-1"))            # a hand-back still waiting for a busy agent
    with flow.conn() as c:
        from moshpit.flow import acceptance as acc_mod
        acc_mod._save(c, "demo", "R-1", status="writing")
        c.commit()
    f.c.portal.call(flow.acceptance_step, "demo")
    assert len(runs) == 1                             # not stalled while sending
    flow._po_sending.discard(("demo", "R-1"))
    with flow.conn() as c:
        acc_mod._save(c, "demo", "R-1", status="review")
        c.commit()
    f.ok(f.decide(gate["id"], "reject", note="Use a negative sum in S2"))
    f.until(lambda: len(runs) == 2, "run after the reject")

    def idle():
        with flow.conn() as c:
            return not flow._po_busy(c, "demo") and ("demo", "R-1") not in flow._po_sending
    f.until(idle, "run ended")
    f.c.portal.call(flow.acceptance_step, "demo")
    f.until(lambda: len(runs) == 3, "restart")
    assert "Use a negative sum in S2" in runs[2] and "## S1: Add two numbers" in runs[2]


def test_waive_closes_the_open_scenarios_gate(acc):
    f = acc
    gate = to_scenario_gate(f)
    f.ok(waive(f, {"note": "a desktop tool, tests come later"}), 201)
    closed = [a for a in f.get("/approvals").json()["items"] if a["id"] == gate["id"]][0]
    assert closed["status"] == "expired" and "waived" in closed["decision_note"]
    assert f.get("/acceptance/items/R-1").json()["status"] == "waived"


def test_waive_keeps_a_scenarios_decision_made_meanwhile(acc):
    f = acc
    gate, ran = to_scenario_gate(f), []

    def on_statement(sql):  # after the waive has read the open gate, before it writes
        if sql.startswith("BEGIN") and not ran:
            ran.append(sql)
            with flow.conn() as c:
                c.execute("UPDATE approval SET status = 'approved' WHERE id = ?", (gate["id"],))
                c.commit()
    flow = f.c.app.state.flow
    with flow.conn() as c:
        c.set_trace_callback(on_statement)
        flow.waive_acceptance(c, "demo", "R-1", "tests come later")
    assert ran and [a for a in f.get("/approvals").json()["items"] if a["id"] == gate["id"]][0]["status"] == "approved"



# viewports -------------------------------------------------------------------------------

VP_RUNNER = '''import json, os, pathlib, sys
item, results, evidence = sys.argv[1:4]
cases, rc = [], 0
for vp in os.environ["MOSHPIT_VIEWPORTS"].split(","):
    d = pathlib.Path(evidence) / f"tests-acceptance-{item}-test-s1-chromium-{vp}"
    d.mkdir(parents=True)
    (d / "test-finished-1.png").write_bytes(vp.encode())
    (d / "video.webm").write_bytes(b"webm")
    if vp == "phone":
        rc = 1
        cases.append(f'<testcase name="test_s1_checks[{vp}]"><failure message="button cut off"/></testcase>')
    else:
        cases.append(f'<testcase name="test_s1_checks[{vp}]"/>')
pathlib.Path(results).write_text("<testsuite>" + "".join(cases) + "</testsuite>")
sys.exit(rc)
'''


def test_the_acceptance_run_sets_the_viewports_and_groups_evidence_by_viewport(acc):
    f = acc
    commit_in(f.repo, {"fake_accept.py": VP_RUNNER}, "viewport runner")
    tid = build_and_test(f, {"S1": "pass", "S2": "pass"})
    r = f.post(f"/tasks/{tid}/merge-request")                       # the phone run fails: one result for the scenario
    assert r.status_code == 409 and "S1: [phone] button cut off" in r.json()["error"]["message"]
    s1 = f.get(f"/acceptance/tasks/{tid}").json()["scenarios"][0]
    assert s1["status"] == "fail" and s1["message"] == "[phone] button cut off"
    assert sorted(s1["by_viewport"]) == ["desktop", "phone"]
    assert [u.rsplit("/", 1)[1] for u in s1["by_viewport"]["phone"]["screenshot"]] == ["phone--test-finished-1.png"]
    assert len(s1["by_viewport"]["desktop"]["video"]) == 1 and len(s1["evidence"]["screenshot"]) == 2
    assert f.c.get(s1["by_viewport"]["phone"]["screenshot"][0]).content == b"phone"
    assert acceptance.settings({"repo_path": str(f.repo)})["viewports"] == ["phone", "desktop"]


def test_acceptance_env_has_the_default_and_the_configured_viewports(tmp_path):
    (tmp_path / ".moshpit").mkdir()
    (tmp_path / ".moshpit" / "project.yaml").write_text("acceptance_viewports: [phone, tablet, bogus]\n")
    assert acceptance.settings({"repo_path": str(tmp_path)})["viewports"] == ["phone", "tablet"]
    spec = {"item": "R-1", "pid": "p", "scenarios": [{"id": "S1"}], "viewports": ["phone", "tablet"],
            "command": ["python3", "-c", "import os;open('env.txt','w').write(os.environ['MOSHPIT_VIEWPORTS']+'|'+os.environ['MOSHPIT_VIEWPORT_SIZES'])"]}
    acceptance.run({}, spec, tmp_path, tmp_path / "data", task_id="T-1", commit=None, timeout=30)
    assert (tmp_path / "env.txt").read_text() == "phone,tablet|phone=390x844,tablet=820x1180"
    assert acceptance.viewport_of("a/b-chromium-phone/x.png") == "phone" and acceptance.viewport_of("desktopless.png") is None


def test_evidence_viewport_comes_from_the_file_and_its_folder_and_unlabelled_files_are_other(tmp_path):
    root = tmp_path / "evidence" / "p" / "R-1" / "S1" / "run1"
    root.mkdir(parents=True)
    for n in ("phone--a.png", "b.png"):
        (root / n).write_bytes(b"x")
    (root / "result.json").write_text(json.dumps({"outcome": "pass", "message": "", "task_id": "T-1", "ran_at": "t"}))
    v = acceptance.scenario_view(tmp_path, "p", "R-1", {"id": "S1"})
    assert sorted(v["by_viewport"]) == ["other", "phone"]
    assert acceptance.viewport_of("tests-x-chromium-phone/video.webm") == "phone"


# the scenario writer's starts go through the start queue ---------------------------------------------------------

def queued(f):
    return f.sql("SELECT task_id, kind, failures, payload FROM start_queue")


def po_run_ids(f):
    return [r["id"] for r in f.sql("SELECT id FROM run WHERE status = 'running' AND agent_id IN"
                                   " (SELECT id FROM agent WHERE role_id = 'po-agent')")]


def test_a_scenario_start_refused_as_busy_is_queued_and_made_at_run_end_with_the_note(acc):
    import threading

    from tests.waiting import hold_open
    f, release, runs = acc, threading.Event(), []

    async def po(client, text, tools):
        runs.append(text)
        await tools.scenarios_write("R-1", f.scenarios, None)
        if len(runs) == 1:
            await hold_open(release)  # the only po-agent stays busy while the PO rejects
            raise RuntimeError("the writer died")  # its end drains the queue; a person's stop would hold its work

    f.script.on["po-agent"] = po
    gate = to_scenario_gate(f)
    f.ok(f.decide(gate["id"], "reject", note="S2 should use a negative sum"))
    f.until(lambda: [(q["task_id"], q["kind"], q["failures"]) for q in queued(f)] == [("item:R-1", "scenarios", 0)],
            "the restart is queued, not lost, and not counted")
    assert len(runs) == 1 and "S2 should use a negative sum" in queued(f)[0]["payload"]
    release.set()
    f.until(lambda: len(runs) == 2, "the scenario writer started when the run ended")
    assert "S2 should use a negative sum" in runs[1]
    f.until(lambda: queued(f) == [], "queue empty")


def test_a_scenario_start_that_fails_three_times_is_given_up_with_an_audit_row(acc, monkeypatch):
    from moshpit.flow import acceptance as acc_mod, start_queue
    from moshpit.runs.manager import RunError
    f = acc
    flow = f.c.app.state.flow
    repo = f.sql("SELECT repo_path FROM project WHERE id = 'demo'")[0]["repo_path"]

    async def refuse(*a, **k):  # refused, not busy, and the message names the repo
        raise RunError(500, "BROKEN", f"cannot start in {repo}/worktree")

    monkeypatch.setattr(flow, "_start", refuse)
    with flow.conn() as c:
        acc_mod.claim(c, "demo", "R-1")  # writing
        start_queue.enqueue(c, "demo", start_queue.item_key("R-1"), "scenarios", "po-agent", {"item": "R-1", "note": ""})
        c.commit()
    for strike in (1, 2):
        f.c.portal.call(flow.drain_start_queue)
        assert [q["failures"] for q in queued(f)] == [strike]
        assert repo not in f.sql("SELECT last_error FROM start_queue")[0]["last_error"]
    f.c.portal.call(flow.drain_start_queue)
    assert queued(f) == []
    assert f.sql("SELECT status FROM scenario_set WHERE item_id = 'R-1'")[0]["status"] == "writing"
    rows_ = f.sql("SELECT detail FROM audit_event WHERE action = 'scenarios not started' AND object_id = 'R-1'")
    assert len(rows_) == 1 and repo not in rows_[0]["detail"] and "<repo>/worktree" in rows_[0]["detail"]
    assert f.po_calls == []


def test_a_queued_scenario_start_for_an_item_no_longer_written_is_dropped(acc):
    from moshpit.flow import start_queue
    f = acc
    with f.c.app.state.flow.conn() as c:  # no scenario set at all for R-7
        start_queue.enqueue(c, "demo", start_queue.item_key("R-7"), "scenarios", "po-agent", {"item": "R-7", "note": ""})
        c.commit()
    f.c.portal.call(f.c.app.state.flow.drain_start_queue)
    assert queued(f) == [] and f.po_calls == []
    assert "dropped queued start" in [a["action"] for a in f.get("/audit", params={"limit": 200}).json()["items"]]


def test_two_drains_at_once_start_one_scenario_writer_for_one_item_even_with_two_free_agents(acc):
    import asyncio

    from moshpit.flow import acceptance as acc_mod, start_queue
    f = acc
    flow = f.c.app.state.flow
    f.ok(f.post("/agents", {"role": "po-agent", "stage_name": "Second PO"}), 201)
    with flow.conn() as c:
        acc_mod.claim(c, "demo", "R-1")
        start_queue.enqueue(c, "demo", start_queue.item_key("R-1"), "scenarios", "po-agent", {"item": "R-1", "note": ""})
        c.commit()

    async def both():
        await asyncio.gather(flow.drain_start_queue(), flow.drain_start_queue())

    f.c.portal.call(both)
    f.until(lambda: f.po_calls, "a scenario writer ran")
    f.c.portal.call(flow.drain_start_queue)  # an event round trip: a second writer would have started by now
    assert len(f.po_calls) == 1 and queued(f) == []


@pytest.mark.parametrize("written", [None, "", "not xml", "<testsuite></testsuite>",
                                     '<testsuite><testcase name="test_s2_other"/></testsuite>'],
                         ids=["no file", "empty file", "not xml", "no test case", "no case of the scenario"])
def test_a_scenario_without_a_test_result_does_not_pass(tmp_path, written):
    write = "" if written is None else f"import sys; open(sys.argv[1], 'w').write({written!r})"
    spec = {"item": "R-1", "pid": "p", "scenarios": [{"id": "S1"}], "command": ["python3", "-c", write, "{results}"]}
    out = acceptance.run({}, spec, tmp_path, tmp_path / "data", task_id="T-1", commit=None, timeout=30)
    assert out["exit_code"] == 0 and not out["ok"]
    [s1] = out["scenarios"]
    assert s1["outcome"] == "fail" and "test_s1" in s1["message"]


def run_cases(tmp_path, ids, cases, **spec):
    """An acceptance run whose results file has these test cases: {name: skipped}. Exit code 0."""
    body = "".join(f'<testcase name="{n}">{"<skipped/>" if skipped else ""}</testcase>' for n, skipped in cases.items())
    write = f"import sys; open(sys.argv[1], 'w').write({f'<testsuite>{body}</testsuite>'!r})"
    spec = {"item": "R-1", "pid": "p", "scenarios": [{"id": i} for i in ids],
            "command": ["python3", "-c", write, "{results}"], **spec}
    out = acceptance.run({}, spec, tmp_path, tmp_path / "data", task_id="T-1", commit=None, timeout=30)
    return out, {s["id"]: s["outcome"] for s in out["scenarios"]}


@pytest.mark.parametrize("ids,name,passed", [
    (["S1", "S1-2"], "test_s1_2_adds", "S1-2"),
    (["login", "login-fails"], "test_login_fails", "login-fails"),
    (["S1", "S2"], "test_s2_x[test_s1]", "S2"),
    (["S1", "S2"], "test_total[test_s1]", None),
    (["S1", "S2"], "test_s2_follows_test_s1", "S2"),
], ids=["a longer id", "a longer word id", "an id in the parameter", "an id only in the parameter", "two ids in a name"])
def test_one_test_counts_for_one_scenario(tmp_path, ids, name, passed):
    out, outcomes = run_cases(tmp_path, ids, {name: False})
    assert not out["ok"] and outcomes == {i: "pass" if i == passed else "fail" for i in ids}


@pytest.mark.parametrize("cases,outcome", [
    ({"test_s1[phone]": False, "test_s1[desktop]": True}, "not-run"),
    ({"test_s1_a": False, "test_s1_b": True}, "not-run"),
    ({"test_s1[phone]": False}, "not-run"),
    ({"test_s1[chromium-phone]": False, "test_s1[chromium-desktop]": False}, "pass"),
    ({"test_s1_saves_the_phone_number": False}, "pass"),
], ids=["one viewport skipped", "one test skipped", "a viewport missing", "both viewports", "a word in the name"])
def test_a_scenario_passes_only_when_all_its_tests_ran_at_every_viewport_they_name(tmp_path, cases, outcome):
    out, outcomes = run_cases(tmp_path, ["S1"], cases, viewports=["phone", "desktop"])
    assert outcomes == {"S1": outcome} and out["ok"] == (outcome == "pass")


def test_a_run_that_did_not_run_a_scenario_replaces_the_old_pass_on_the_page(tmp_path):
    for skipped in (False, True):
        run_cases(tmp_path, ["S1"], {"test_s1": skipped})
    view = acceptance.scenario_view(tmp_path / "data", "p", "R-1", {"id": "S1"})
    assert view["status"] == "not-run" and view["message"]


def test_evidence_in_a_path_that_names_two_scenarios_goes_to_the_test_not_to_the_file(tmp_path):
    ids, path = ["S1", "S2", "S2-1"], "tests-acceptance-r-1-test-s1-py-test-s2-adds-chromium-phone/trace.zip"
    write = ("import os, sys; out = sys.argv[1] + '/' + " + repr(path) + "; os.makedirs(os.path.dirname(out));"
             " open(out, 'w').write('x'); open(sys.argv[2], 'w').write('<testsuite/>')")
    acceptance.run({}, {"item": "R-1", "pid": "p", "scenarios": [{"id": i} for i in ids],
                        "command": ["python3", "-c", write, "{evidence}", "{results}"]},
                   tmp_path, tmp_path / "data", task_id="T-1", commit=None, timeout=30)
    held = {i: len(acceptance.scenario_view(tmp_path / "data", "p", "R-1", {"id": i})["evidence"]["trace"]) for i in ids}
    assert held == {"S1": 0, "S2": 1, "S2-1": 0}


@pytest.mark.parametrize("cases,at_fault", [
    ({"test_s1": True}, "the tests"),
    ({"test_s1[phone]": False}, "the tests"),
    ({"test_other": False}, "the tests"),
    ({}, "the tests"),
    ({"test_s1[phone]": "fail", "test_s1[desktop]": False}, "the feature"),
    ({"tests.acceptance.R-1.test_story": "fail"}, "the feature"),
], ids=["skipped", "a viewport missing", "no test of the scenario", "no test case", "a test failed",
        "the test file did not load"])
def test_the_builder_is_told_to_fix_the_feature_only_when_a_test_of_it_failed(tmp_path, cases, at_fault):
    tags = {True: "<skipped/>", "fail": '<failure message="boom"/>', False: ""}
    body = "".join(f'<testcase name="{n}">{tags[how]}</testcase>' for n, how in cases.items())
    write = f"import sys; open(sys.argv[1], 'w').write({f'<testsuite>{body}</testsuite>'!r})"
    spec = {"item": "R-1", "pid": "p", "scenarios": [{"id": "S1"}], "viewports": ["phone", "desktop"],
            "command": ["python3", "-c", write, "{results}"]}
    out = acceptance.run({}, spec, tmp_path, tmp_path / "data", task_id="T-1", commit=None, timeout=30)
    said = service.merge_check_message({"reason": "acceptance_fail", "item": "R-1", "scenarios": out["scenarios"]}, "main")
    assert ("fix the feature" in said) == (at_fault == "the feature")
    assert ("waive the acceptance" in said) == (at_fault == "the tests")


# a builder done before the scenarios are saved ----------------------------------------------------

def refuse_po(f):
    """A role config no start accepts: refused before anything is launched, and the claim is let go."""
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE role SET mcp_servers = '[\"elsewhere\"]' WHERE project_id = 'demo' AND id = 'po-agent'")
        c.commit()


def done_builder(f):
    f.script.on["reviewer"] = approve_all
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD + "# built\n"})
    f.ok(f.post("/tasks/T-1/assign"), 201)
    f.wait_task("T-1", "review")
    f.until(lambda: f.get("/tasks/T-1/checks").json()["reviews"], "review of T-1")


def test_a_builder_done_before_the_item_is_claimed_waits_and_is_not_exempt_later(acc):
    f = acc
    refuse_po(f)
    f.plan_and_approve_specs()
    f.until(lambda: f.sql("SELECT 1 FROM audit_event WHERE action = 'scenarios not started'"), "refused")
    with f.c.app.state.flow.conn() as c:  # as an item the pass has not come to: it ends at the first refused start
        c.execute("DELETE FROM scenario_set")
        c.commit()
    done_builder(f)
    err = f.post("/tasks/T-1/merge-request").json()["error"]
    assert err["code"] == "ACCEPTANCE_PENDING" and "not written yet" in err["message"]
    f.c.portal.call(f.c.app.state.flow.acceptance_step, "demo")  # claimed now, late
    assert f.sql("SELECT status, exempt FROM scenario_set") == [{"status": "writing", "exempt": "[]"}]
    assert f.post("/tasks/T-1/merge-request").json()["error"]["code"] == "ACCEPTANCE_PENDING"


def test_an_item_skipped_after_the_builder_waited_lets_it_go(acc):
    f = acc
    flow = f.c.app.state.flow
    refuse_po(f)
    f.plan_and_approve_specs()
    f.until(lambda: f.sql("SELECT 1 FROM audit_event WHERE action = 'scenarios not started'"), "refused")
    done_builder(f)
    asked = []

    async def fake(pid, tid):
        asked.append(tid)
    flow.auto_merge_request = True
    flow._auto_merge_request = fake
    with flow.conn() as c:  # no agent for the role: the item is skipped
        c.execute("UPDATE agent SET def_status = 'retired' WHERE project_id = 'demo' AND role_id = 'po-agent'")
        c.execute("UPDATE role SET mcp_servers = '[]' WHERE project_id = 'demo' AND id = 'po-agent'")
        c.commit()
    f.c.portal.call(flow.acceptance_step, "demo")
    f.until(lambda: asked == ["T-1"], "the waiting builder asks again")
