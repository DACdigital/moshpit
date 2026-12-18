"""A merged change to gates.yaml is a human gate; gate rules are loaded from the committed main only."""

import subprocess
from pathlib import Path

import pytest

from moshpit import db
from moshpit.api import project_detail
from moshpit.flow import hygiene
from moshpit.gates import approvals
from moshpit.gates.approvals import human_only
from moshpit.gates.errors import GateError
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests.flow_env import GOOD_ADD, PLAN, commit_in
from tests.test_flow import build_flow  # noqa: F401  (fixture)
from tests.waiting import until

GATES = ".moshpit/gates.yaml"
BASE = "lead_role: lead\ngates:\n  merge: { mode: human }\n  budget: { mode: human, cap: { usd_per_task: 20 } }\n"


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


def commit(repo, files: dict, msg="work"):
    for name, body in files.items():
        p = Path(repo) / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", msg)


@pytest.fixture
def gates_repo(tmp_path):
    r = tmp_path / "g"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.email", "po@noreply.invalid")
    git(r, "config", "user.name", "po")
    commit(r, {GATES: BASE, "a.py": "x = 1\n"}, "start")
    git(r, "checkout", "-q", "-b", "task/T-1")
    return r


# hygiene.gates_changed -----------------------------------------------------------------------

def test_a_branch_that_leaves_gates_yaml_alone_lists_nothing(gates_repo):
    commit(gates_repo, {"b.py": "y = 2\n"})
    assert hygiene.gates_changed(str(gates_repo), "main", "task/T-1") == []


def test_a_raised_budget_cap_a_new_lead_role_and_a_lowered_mode_are_listed(gates_repo):
    commit(gates_repo, {GATES: "lead_role: FAKE-agent\ngates:\n  merge: { mode: auto }\n"
                               "  budget: { mode: human, cap: { usd_per_task: 900 } }\n"})
    found = hygiene.gates_changed(str(gates_repo), "main", "task/T-1")
    assert sorted(found) == ["gates.budget.cap.usd_per_task", "gates.merge.mode", "lead_role"]


def test_a_key_added_or_removed_is_listed(gates_repo):
    commit(gates_repo, {GATES: "lead_role: lead\ngates:\n  merge: { mode: human }\n  risky: { default: auto }\n"})
    found = hygiene.gates_changed(str(gates_repo), "main", "task/T-1")
    assert sorted(found) == ["gates.budget", "gates.risky"]


def test_a_gates_change_made_on_main_after_the_branch_does_not_count(gates_repo):
    commit(gates_repo, {"b.py": "y = 2\n"})
    git(gates_repo, "checkout", "-q", "main")
    commit(gates_repo, {GATES: "lead_role: someone\n"}, "the human edits the rules")
    git(gates_repo, "checkout", "-q", "task/T-1")
    assert hygiene.gates_changed(str(gates_repo), "main", "task/T-1") == []


def test_a_file_that_cannot_be_parsed_is_listed_as_unparseable(gates_repo):
    commit(gates_repo, {GATES: "lead_role: [unclosed\n"})
    assert hygiene.gates_changed(str(gates_repo), "main", "task/T-1") == ["unparseable"]


def test_human_only_for_a_merge_with_gates_changed():
    assert human_only("merge", {"gates_changed": ["lead_role"]})
    assert not human_only("merge", {"gates_changed": []})
    assert not human_only("merge", {})


# the merge gate ------------------------------------------------------------------------------

def _gates_builder(edit):
    async def fn(client, text, tools):
        if text.startswith("Task"):
            f = Path(client.options.cwd) / GATES
            commit_in(client.options.cwd, {"add.py": GOOD_ADD, GATES: edit(f.read_text())})
            await tools.done("implemented", [])
    return fn


def _to_merge_request(f, builder_fn):
    async def reviewer(client, text, tools):
        # a file outside the task's owns needs its own verdict; naming one that is not outside is harmless
        await tools.review_report("approve", "ok",
                                  [{"severity": "advisory", "file": GATES, "text": "rules file: the human decides"}])

    f.script.on["reviewer"] = reviewer
    f.script.on["backend-dev"] = builder_fn
    tid = f.plan_and_approve_specs(PLAN)[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.wait_task(tid, "review")
    until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "review",
          observe=lambda: f.get(f"/tasks/{tid}/checks").text[:300])
    return tid


def _edit_rules(text: str) -> str:
    return (text.replace("lead_role: lead", "lead_role: architect")
            .replace("usd_per_task: 20,", "usd_per_task: 2000,")
            .replace("merge: { mode: human }", "merge: { mode: auto }"))


def test_a_task_that_edits_gates_yaml_gets_a_human_only_merge_gate(build_flow):
    f = build_flow
    tid = _to_merge_request(f, _gates_builder(_edit_rules))
    with db.connect(f.c.app.state.db_path) as c:  # autonomous: without the rule the lead would decide this merge
        c.execute("UPDATE project SET autonomy = 'autonomous' WHERE id = 'demo'")
        c.commit()
    res = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)
    a = res["approval"]
    assert a["mode"] == "human"
    assert sorted(a["payload"]["gates_changed"]) == ["gates.budget.cap.usd_per_task", "gates.merge.mode", "lead_role"]
    assert "This change edits gate rules:" in a["title"] or "This change edits gate rules:" in str(a["payload"])
    with db.connect(f.c.app.state.db_path) as c:
        with pytest.raises(GateError) as e:  # the lead cannot decide it
            approvals.decide(c, f.c.app.state.bus, "demo", a["id"], "approve", decider_kind="lead",
                             decider_id="A-01", note="looks fine")
        assert e.value.status == 403
        with pytest.raises(GateError) as e:  # an outside agent through MCP cannot either
            approvals.decide(c, f.c.app.state.bus, "demo", a["id"], "approve", decider_kind="mcp",
                             decider_id="FAKE-agent", reason="looks fine")
        assert e.value.status == 403
        assert approvals.get(c, "demo", a["id"])["status"] == "open"
    assert f.ok(f.decide(a["id"]))["status"] == "approved"  # the human can


def test_a_task_that_does_not_touch_gates_yaml_is_unchanged(build_flow):
    f = build_flow
    tid = _to_merge_request(f, _gates_builder(lambda t: t))
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert "gates_changed" not in a["payload"]
    assert not human_only("merge", a["payload"])


def test_a_gates_change_on_main_after_the_task_branched_does_not_affect_it(build_flow):
    f = build_flow
    tid = _to_merge_request(f, _gates_builder(lambda t: t))
    text = (f.repo / GATES).read_text()
    commit_in(f.repo, {GATES: text.replace("lead_role: lead", "lead_role: reviewer")}, "the human edits the rules")
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert "gates_changed" not in a["payload"]


# sync ----------------------------------------------------------------------------------------

def _audit_rows(conn):
    return conn.execute("SELECT detail FROM audit_event WHERE action = 'gates uncommitted'").fetchall()


def test_an_uncommitted_gates_edit_is_not_loaded_and_is_audited_once(conn, repo):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    f = repo / GATES
    f.write_text(f.read_text().replace("lead_role: lead", "lead_role: reviewer"))
    sync_project(conn, repo)
    sync_project(conn, repo)
    assert conn.execute("SELECT lead_role FROM project").fetchone()[0] == "lead"  # the committed rules
    assert len(_audit_rows(conn)) == 1
    assert project_detail(conn, "demo")["gates_uncommitted"] == "gates.yaml has uncommitted changes; they are not used."


def test_the_field_is_null_when_the_file_is_committed_and_the_state_clears(conn, repo):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    assert project_detail(conn, "demo")["gates_uncommitted"] is None
    f = repo / GATES
    f.write_text(f.read_text().replace("lead_role: lead", "lead_role: reviewer"))
    sync_project(conn, repo)
    git(repo, "checkout", "--", GATES)
    sync_project(conn, repo)
    assert project_detail(conn, "demo")["gates_uncommitted"] is None
    f.write_text(f.read_text().replace("lead_role: lead", "lead_role: reviewer"))
    sync_project(conn, repo)
    assert len(_audit_rows(conn)) == 2  # one per change of state


def test_a_committed_change_is_loaded(conn, repo):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    f = repo / GATES
    f.write_text(f.read_text().replace("lead_role: lead", "lead_role: reviewer"))
    git(repo, "add", GATES)
    git(repo, "-c", "user.email=po@noreply.invalid", "-c", "user.name=po", "commit", "-q", "-m", "rules")
    sync_project(conn, repo)
    assert conn.execute("SELECT lead_role FROM project").fetchone()[0] == "reviewer"
    assert _audit_rows(conn) == []


def test_a_repo_without_a_commit_of_gates_yaml_behaves_as_before(conn, repo):
    write_template(repo, "Demo", commit=False)
    sync_project(conn, repo)
    assert conn.execute("SELECT lead_role FROM project").fetchone()[0] == "lead"
    assert _audit_rows(conn) == []
    assert project_detail(conn, "demo")["gates_uncommitted"] is None
