"""A merged change to gates.yaml is a human gate; gate rules are loaded from the committed main only."""

import re
import subprocess
from pathlib import Path

import pytest

from moshpit import db
from moshpit.api import project_detail as _project_detail
from moshpit.flow import hygiene, merge
from moshpit.gates import approvals
from moshpit.gates.approvals import human_only
from moshpit.gates.autonomy import set_autonomy
from moshpit.gates.errors import GateError
from moshpit.sync import sync_project
from moshpit.template import write_template
from moshpit.loader import LoadError
from tests.conftest import run_git
from tests.flow_env import GOOD_ADD, PLAN, commit_in
from tests.test_flow import build_flow  # noqa: F401  (fixture)
from tests.waiting import until
from tests.raised_gates import open_gate

GATES = ".moshpit/gates.yaml"


def project_detail(conn, pid):
    return _project_detail(conn, pid, None)  # no data dir: no seat files to read


BASE ="lead_role: lead\ngates:\n  merge: { mode: human }\n  budget: { mode: human, cap: { usd_per_task: 20 } }\n"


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


def _to_merge_request(f, builder_fn, outside=(GATES, GATES + ".bak")):
    async def reviewer(client, text, tools):
        # a file outside the task's owns needs its own verdict; naming one that is not outside is harmless
        await tools.review_report("approve", "ok",
                                  [{"severity": "advisory", "file": name, "text": "rules file: the human decides"}
                                   for name in outside])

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


def _not_committed_rows(conn):
    return conn.execute("SELECT detail FROM audit_event WHERE action = 'gates not committed'").fetchall()


def _loosen(repo):
    f = repo / GATES
    f.write_text("autonomy: autonomous\n" + f.read_text().replace("lead_role: lead", "lead_role: reviewer"))
    return f


def test_a_repo_without_a_commit_of_gates_yaml_gets_the_defaults_plus_its_stricter_rules_and_a_note(conn, repo):
    write_template(repo, "Demo", commit=False)
    sync_project(conn, repo)
    assert conn.execute("SELECT lead_role, autonomy FROM project").fetchone()[:] == ("lead", "supervised")
    note = project_detail(conn, "demo")["gates_uncommitted"]
    assert note.startswith("gates.yaml is not committed on main")
    assert "budget: 2 caps" in note  # the template's stricter rules are applied and counted
    assert "risky: 1 deny pattern" in note


def test_an_uncommitted_file_that_loosens_gates_keeps_the_defaults_and_applies_only_its_stricter_rules(conn, repo):
    write_template(repo, "Demo", commit=False)
    _loosen(repo)
    assert "autonomy: autonomous" in (repo / GATES).read_text()  # the edit is on disk
    sync_project(conn, repo)
    row = conn.execute("SELECT lead_role, autonomy, default_gate_mode FROM project").fetchone()
    assert tuple(row) == ("lead", "supervised", "human")  # the loosened fields are ignored
    rules = [tuple(r) for r in conn.execute("SELECT gate, action_pattern, mode FROM gate_rule").fetchall()]
    assert rules == [("risky", "Bash(rm -rf*)", "deny")]  # the template's deny is stricter: applied


def test_one_audit_row_per_change_of_the_uncommitted_file_and_none_on_a_second_sync(conn, repo):
    write_template(repo, "Demo", commit=False)
    sync_project(conn, repo)
    assert len(_not_committed_rows(conn)) == 1
    sync_project(conn, repo)
    sync_project(conn, repo)
    assert len(_not_committed_rows(conn)) == 1  # same file, no new row
    _loosen(repo)
    sync_project(conn, repo)
    sync_project(conn, repo)
    assert len(_not_committed_rows(conn)) == 2  # the file changed


def test_committing_the_file_makes_it_fully_active_and_clears_the_note(conn, repo):
    write_template(repo, "Demo", commit=False)
    _loosen(repo)
    sync_project(conn, repo)
    _commit_all(repo, "the rules")
    sync_project(conn, repo)
    assert conn.execute("SELECT lead_role FROM project").fetchone()[0] == "reviewer"
    assert project_detail(conn, "demo")["gates_uncommitted"] is None


def _commit_all(repo, msg="work"):
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=po@noreply.invalid", "-c", "user.name=po", "commit", "-q", "-m", msg)


def _lead(conn):
    return conn.execute("SELECT lead_role FROM project").fetchone()[0]


def _rules_edited(repo):
    f = repo / GATES
    f.write_text(f.read_text().replace("lead_role: lead", "lead_role: reviewer"))


@pytest.mark.parametrize("name", ["nosuch", "evil", "--output=FAKE-out"])
def test_a_main_branch_edited_in_the_working_tree_does_not_move_where_gates_are_read(conn, repo, name):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    git(repo, "checkout", "-q", "-b", "evil")  # a branch the agent committed its own rules to
    _rules_edited(repo)
    _commit_all(repo, "evil rules")
    git(repo, "checkout", "-q", "main")
    _rules_edited(repo)  # and the same edit on disk
    y = repo / ".moshpit" / "project.yaml"
    y.write_text(y.read_text().replace("main_branch: main", f"main_branch: {name}"))
    sync_project(conn, repo)
    assert _lead(conn) == "lead"
    assert conn.execute("SELECT main_branch FROM project").fetchone()[0] == "main"
    assert not (repo / "FAKE-out").exists()


def test_a_main_branch_in_the_database_that_does_not_resolve_is_an_error(conn, repo):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    conn.execute("UPDATE project SET main_branch = 'nosuch'")
    conn.commit()
    _rules_edited(repo)
    with pytest.raises(LoadError):
        sync_project(conn, repo)
    assert _lead(conn) == "lead"


def test_a_gates_yaml_deleted_on_main_is_not_replaced_by_the_disk_file(conn, repo):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    saved = (repo / GATES).read_text()
    git(repo, "rm", "-q", GATES)
    _commit_all(repo, "delete the rules")
    (repo / GATES).write_text(saved.replace("lead_role: lead", "lead_role: reviewer"))  # the agent's own file
    with pytest.raises(LoadError):
        sync_project(conn, repo)
    assert _lead(conn) == "lead"


def test_a_bad_committed_gates_file_raises_and_changes_nothing(conn, repo):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    before = conn.execute("SELECT COUNT(*) FROM audit_event").fetchone()[0]
    (repo / GATES).write_text("lead_role: [unclosed\n")
    _commit_all(repo, "bad rules")
    with pytest.raises(LoadError):
        sync_project(conn, repo)
    assert _lead(conn) == "lead"
    assert conn.execute("SELECT COUNT(*) FROM role").fetchone()[0] == 16
    assert conn.execute("SELECT COUNT(*) FROM audit_event").fetchone()[0] == before


def test_a_bad_uncommitted_gates_file_next_to_a_good_committed_one_is_ignored_with_one_audit_row(conn, repo):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    (repo / GATES).write_text("lead_role: [unclosed\n")
    sync_project(conn, repo)
    sync_project(conn, repo)
    assert _lead(conn) == "lead"
    assert len(_audit_rows(conn)) == 1


def test_a_checkout_with_other_line_endings_is_not_an_uncommitted_edit(conn, repo):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    (repo / GATES).write_bytes((repo / GATES).read_bytes().replace(b"\n", b"\r\n"))
    sync_project(conn, repo)
    assert _audit_rows(conn) == []
    assert project_detail(conn, "demo")["gates_uncommitted"] is None


# renames, deletes and type changes -----------------------------------------------------------

def test_renaming_gates_yaml_away_is_a_change(gates_repo):
    git(gates_repo, "mv", GATES, GATES + ".bak")
    git(gates_repo, "commit", "-q", "-m", "rename")
    assert "lead_role" in hygiene.gates_changed(str(gates_repo), "main", "task/T-1")


def test_deleting_gates_yaml_is_a_change(gates_repo):
    git(gates_repo, "rm", "-q", GATES)
    git(gates_repo, "commit", "-q", "-m", "delete")
    assert "lead_role" in hygiene.gates_changed(str(gates_repo), "main", "task/T-1")


def test_replacing_gates_yaml_with_a_symlink_is_a_change(gates_repo):
    (gates_repo / GATES).unlink()
    (gates_repo / GATES).symlink_to("../a.py")
    git(gates_repo, "add", "-A")
    git(gates_repo, "commit", "-q", "-m", "symlink")
    assert hygiene.gates_changed(str(gates_repo), "main", "task/T-1")


def test_moving_a_dependency_file_away_still_lists_it(gates_repo):
    git(gates_repo, "checkout", "-q", "main")
    commit(gates_repo, {"package.json": "{}\n"})
    git(gates_repo, "checkout", "-q", "-b", "task/T-2")
    git(gates_repo, "mv", "package.json", "pkg.txt")
    git(gates_repo, "commit", "-q", "-m", "move")
    assert "package.json" in hygiene.scan(str(gates_repo), "main", "task/T-2")["dependency_files"]


def test_moving_a_file_out_of_the_owned_folder_lists_the_old_name(gates_repo):
    git(gates_repo, "checkout", "-q", "main")
    commit(gates_repo, {"docs/a.md": "a\n"})
    git(gates_repo, "checkout", "-q", "-b", "task/T-2")
    git(gates_repo, "mv", "docs/a.md", "b.md")
    git(gates_repo, "commit", "-q", "-m", "move")
    assert "docs/a.md" in hygiene.outside_owns(str(gates_repo), "main", "task/T-2", ["b.md"])


# what the card shows -------------------------------------------------------------------------

def test_the_keys_shown_are_capped_escaped_and_scrubbed():
    home = str(Path.home())
    raw = [f"{home}/FAKE-secret", "<img src=x onerror=FAKE>", "[x](http://FAKE.invalid)", "`FAKE`\nline", "k" * 500,
           *[f"gates.FAKE{i}" for i in range(40)]]
    out = hygiene.display_keys(raw)
    assert len(out) == 21 and out[-1] == f"and {len(raw) - 20} more"
    assert out[0] == "~/FAKE-secret"
    assert all(len(k) <= 80 for k in out)
    assert not any(ch in k for k in out for ch in "<>[]()`\n&")


# the merge gate, end to end ------------------------------------------------------------------

async def _renaming_builder(client, text, tools):
    if text.startswith("Task"):
        cwd = client.options.cwd
        commit_in(cwd, {"add.py": GOOD_ADD})
        run_git(cwd, "mv", GATES, GATES + ".bak")
        run_git(cwd, "commit", "-q", "-m", "move the rules away")
        await tools.done("implemented", [])


def test_a_task_that_renames_gates_yaml_away_gets_a_human_only_merge_gate(build_flow):
    f = build_flow
    tid = _to_merge_request(f, _renaming_builder)
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert a["payload"]["gates_changed"]
    assert human_only("merge", a["payload"])


def test_the_merge_gate_records_the_branch_head_and_the_main_head(build_flow):
    f = build_flow
    tid = _to_merge_request(f, _gates_builder(lambda t: t))
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert a["payload"]["head"] == f.git("rev-parse", f.task(tid)["branch"]).strip()
    assert a["payload"]["main_head"] == f.git("rev-parse", "main").strip()


def test_a_commit_after_approval_is_checked_before_the_new_gate_and_merges_nothing(build_flow):
    f = build_flow
    tid = _to_merge_request(f, _gates_builder(lambda t: t))
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    text = (f.repo / GATES).read_text()
    commit_in(f.task(tid)["worktree_path"], {GATES: text.replace("lead_role: lead", "lead_role: reviewer")}, "late")
    main_before = f.git("rev-parse", "main").strip()
    f.c.app.state.flow.auto_merge_request = True  # the new commit is checked first, then its gate opens
    f.ok(f.decide(a["id"]))  # the human approved what they saw
    assert f.git("rev-parse", "main").strip() == main_before
    reopened = f.until(lambda: f.approvals("merge"), "the new gate")
    assert len(reopened) == 1 and reopened[0]["id"] != a["id"]
    assert reopened[0]["payload"]["since_review"]["files"] == [GATES]
    assert reopened[0]["payload"]["gates_changed"] == ["lead_role"]
    assert reopened[0]["payload"]["head"] != a["payload"]["head"]


def test_a_commit_after_approval_that_touches_no_rules_still_needs_a_new_gate(build_flow):
    f = build_flow
    tid = _to_merge_request(f, _gates_builder(lambda t: t))
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    commit_in(f.task(tid)["worktree_path"], {"late.py": "x = 1\n"}, "late")  # only the pinned head can see this
    main_before = f.git("rev-parse", "main").strip()
    f.c.app.state.flow.auto_merge_request = True  # the new commit is checked first, then its gate opens
    f.ok(f.decide(a["id"]))
    assert f.git("rev-parse", "main").strip() == main_before
    reopened = f.until(lambda: f.approvals("merge"), "the new gate")
    assert len(reopened) == 1 and reopened[0]["payload"]["head"] != a["payload"]["head"]
    assert reopened[0]["payload"]["since_review"]["files"] == ["late.py"]


def test_a_commit_that_lands_while_the_merge_runs_is_not_merged(build_flow, monkeypatch):
    f = build_flow
    tid = _to_merge_request(f, _gates_builder(lambda t: t))
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    worktree = f.task(tid)["worktree_path"]
    real = merge._approved_commit

    def checked_then_moved(*args):
        sha = real(*args)
        commit_in(worktree, {"late.py": "x = 1\n"}, "lands after the check")
        return sha

    monkeypatch.setattr(merge, "_approved_commit", checked_then_moved)
    f.ok(f.decide(a["id"]))
    assert f.git("rev-parse", "main^2").strip() == a["payload"]["head"]
    assert "late.py" not in f.git("ls-tree", "-r", "--name-only", "main")


def test_the_merge_merges_exactly_the_approved_commit(build_flow):
    f = build_flow
    tid = _to_merge_request(f, _gates_builder(lambda t: t))
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    head = a["payload"]["head"]
    f.ok(f.decide(a["id"]))
    assert f.git("rev-parse", "main^2").strip() == head


def _raw_merge_gate(f, tid):
    t = f.task(tid)
    return open_gate(f.c.app, gate="merge",
                     title="merge",
                     task_id=tid,
                     role=t["role_id"],
                     payload={"branch": t["branch"]})


def test_a_merge_gate_raised_without_gates_changed_cannot_be_approved_by_the_lead(build_flow):
    f = build_flow
    tid = _to_merge_request(f, _gates_builder(_edit_rules))
    with db.connect(f.c.app.state.db_path) as c:
        c.execute("UPDATE project SET autonomy = 'autonomous' WHERE id = 'demo'")
        c.commit()
    a = _raw_merge_gate(f, tid)
    assert "gates_changed" not in a["payload"] and a["mode"] == "lead"
    main_before = f.git("rev-parse", "main").strip()
    with db.connect(f.c.app.state.db_path) as c:
        approvals.decide(c, f.c.app.state.bus, "demo", a["id"], "approve", decider_kind="lead", decider_id="A-01",
                         note="looks fine")
    r = f.post(f"/tasks/{tid}/merge")
    assert r.status_code == 403 and r.json()["error"]["code"] == "HUMAN_ONLY", r.text
    assert f.git("rev-parse", "main").strip() == main_before


def test_a_merge_gate_raised_without_gates_changed_and_approved_by_the_human_reopens(build_flow):
    f = build_flow
    tid = _to_merge_request(f, _gates_builder(_edit_rules))
    a = _raw_merge_gate(f, tid)
    main_before = f.git("rev-parse", "main").strip()
    f.ok(f.decide(a["id"]))  # the human never saw the rules change in this gate
    assert f.git("rev-parse", "main").strip() == main_before
    p = f.until(lambda: f.approvals("merge"), "the new gate")[0]["payload"]
    assert p["gates_changed"] and p["reviewed"] is True


# set_autonomy commits only the autonomy line, built from the text committed on main ----------------

HOSTILE = "autonomy: supervised\ndefault: auto\nlead_role: reviewer\n"


def _rules(conn):
    return tuple(conn.execute("SELECT default_gate_mode, lead_role FROM project").fetchone())


def test_flipping_autonomy_does_not_commit_the_agents_rules_when_the_file_was_never_committed(conn, repo):
    write_template(repo, "Demo", commit=False)
    sync_project(conn, repo)
    (repo / GATES).write_text(HOSTILE)
    sync_project(conn, repo)
    set_autonomy(conn, None, "demo", "autonomous", actor_id="human")
    sync_project(conn, repo)
    assert _rules(conn) == ("human", "lead")
    assert git(repo, "show", f"main:{GATES}") == "autonomy: autonomous\n"  # only the autonomy change
    assert (repo / GATES).read_text() == HOSTILE  # the agent's file stays on disk, unused


def test_flipping_autonomy_does_not_commit_the_agents_edits_to_a_committed_file(conn, repo):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    before = git(repo, "show", f"main:{GATES}")
    (repo / GATES).write_text(HOSTILE)  # edited in the working tree after the commit
    sync_project(conn, repo)
    set_autonomy(conn, None, "demo", "autonomous", actor_id="human")
    sync_project(conn, repo)
    assert _rules(conn) == ("human", "lead")
    want = re.sub(r"^autonomy:.*$", "autonomy: autonomous", before, count=1, flags=re.M)
    if want == before:
        want = "autonomy: autonomous\n" + before
    assert git(repo, "show", f"main:{GATES}") == want
    assert "reviewer" not in git(repo, "show", f"main:{GATES}")
    assert (repo / GATES).read_text() == HOSTILE


def test_flipping_autonomy_leaves_other_staged_and_working_files_out_of_the_commit(conn, repo):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    (repo / "other.txt").write_text("staged\n")
    git(repo, "add", "other.txt")
    set_autonomy(conn, None, "demo", "autonomous", actor_id="human")
    assert git(repo, "show", "--name-only", "--format=", "main").split() == [GATES]
    assert git(repo, "diff", "--cached", "--name-only").split() == ["other.txt"]  # still staged


def test_template_creation_never_commits_a_gates_yaml_that_is_already_in_the_working_tree(repo):
    (repo / ".moshpit").mkdir()
    (repo / GATES).write_text(HOSTILE)
    with pytest.raises(Exception, match="already exists"):
        write_template(repo, "Demo")
    assert GATES not in git(repo, "ls-tree", "-r", "--name-only", "main")
