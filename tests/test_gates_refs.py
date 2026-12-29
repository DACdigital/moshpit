"""The gate code reads git through commit ids, never through a name an agent can shadow with a tag."""

import re
import subprocess
import threading

import pytest

from moshpit import db, privacy, sync
from moshpit.flow import checks, hygiene
from moshpit.gates import approvals
from moshpit.gates.approvals import human_only
from moshpit.gates.errors import GateError
from tests.flow_env import commit_in
from tests.test_flow import build_flow  # noqa: F401  (fixture)
from tests.test_gates_changed import (GATES, _edit_rules, _gates_builder, _raw_merge_gate, _to_merge_request,
                                      commit, gates_repo)  # noqa: F401  (fixture)

SHA = re.compile(r"^[0-9a-f]{40}$")


def _autonomous(f):
    with db.connect(f.c.app.state.db_path) as c:  # without the rule the lead would decide this merge
        c.execute("UPDATE project SET autonomy = 'autonomous' WHERE id = 'demo'")
        c.commit()


def _lead_decide(f, approval_id):
    with db.connect(f.c.app.state.db_path) as c:
        approvals.decide(c, f.c.app.state.bus, "demo", approval_id, "approve", decider_kind="lead",
                         decider_id="A-01", note="looks fine")


# B1: a tag shadows a bare branch name --------------------------------------------------------

def test_a_tag_named_like_the_main_branch_does_not_hide_a_rules_change(build_flow):
    f = build_flow
    tid = _to_merge_request(f, _gates_builder(_edit_rules))
    _autonomous(f)
    f.git("tag", "main", f.task(tid)["branch"])  # `main` now names the branch head first, so a bare diff is empty
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert sorted(a["payload"]["gates_changed"]) == ["gates.budget.cap.usd_per_task", "gates.merge.mode", "lead_role"]
    assert a["mode"] == "human"
    with pytest.raises(GateError) as e:
        _lead_decide(f, a["id"])
    assert e.value.status == 403


def test_a_tag_named_like_the_task_branch_does_not_hide_a_rules_change(build_flow):
    f = build_flow
    tid = _to_merge_request(f, _gates_builder(_edit_rules))
    _autonomous(f)
    f.git("tag", f.task(tid)["branch"], "main")  # the branch name now names main first
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert a["payload"]["gates_changed"]
    assert a["payload"]["head"] == f.git("rev-parse", f"refs/heads/{f.task(tid)['branch']}").strip()
    with pytest.raises(GateError) as e:
        _lead_decide(f, a["id"])
    assert e.value.status == 403


def test_a_tag_named_main_made_after_the_gate_does_not_let_the_lead_merge_it(build_flow):
    f = build_flow
    tid = _to_merge_request(f, _gates_builder(_edit_rules))
    _autonomous(f)
    a = _raw_merge_gate(f, tid)  # a gate that does not show the rules change
    assert a["mode"] == "lead"
    f.git("tag", "main", f.task(tid)["branch"])
    main_before = f.git("rev-parse", "refs/heads/main").strip()
    _lead_decide(f, a["id"])
    r = f.post(f"/tasks/{tid}/merge")
    assert r.status_code == 403 and r.json()["error"]["code"] == "HUMAN_ONLY", r.text
    assert f.git("rev-parse", "refs/heads/main").strip() == main_before


def test_the_reopened_gate_lists_the_rules_change_under_a_tag_named_main(build_flow):
    f = build_flow
    tid = _to_merge_request(f, _gates_builder(_edit_rules))
    a = _raw_merge_gate(f, tid)
    f.git("tag", "main", f.task(tid)["branch"])
    f.ok(f.decide(a["id"]))  # the human never saw the rules change in this gate
    p = f.until(lambda: f.approvals("merge"), "the new gate")[0]["payload"]
    assert p["gates_changed"] and p["reviewed"] is True


def test_every_check_gets_commit_ids_not_names(build_flow, monkeypatch):
    f = build_flow
    tid = _to_merge_request(f, _gates_builder(lambda t: t))
    seen = {}
    for name in ("scan", "gates_changed", "dependency_files"):
        real = getattr(hygiene, name)  # bind now: the setattr below replaces hygiene.name
        def spy(*args, _real=real, _name=name, **kw):
            seen.setdefault(_name, []).append(args[1:3])
            return _real(*args, **kw)
        monkeypatch.setattr(hygiene, name, spy)
    f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)
    for name, calls in seen.items():
        assert calls and all(SHA.match(x) for pair in calls for x in pair), (name, calls)


def test_a_new_worktree_starts_from_the_main_branch_not_a_tag(build_flow):
    f = build_flow
    commit_in(f.repo, {"later.py": "x = 1\n"}, "later")
    f.git("rev-parse", "refs/heads/main").strip()
    f.git("tag", "main", f.git("rev-parse", "refs/heads/main~1").strip())  # a tag `main` at the older commit; the branch is one ahead
    from moshpit.worktree import WorktreeManager
    wt = WorktreeManager(str(f.repo), "wt", "main").create("T-99")
    assert wt.head == f.git("rev-parse", "refs/heads/main").strip()


# S1: a gate with no head ---------------------------------------------------------------------

def test_a_merge_gate_with_no_head_reopens_and_merges_nothing(build_flow):
    f = build_flow
    tid = _to_merge_request(f, _gates_builder(lambda t: t))  # no rules change, no dependency change
    a = _raw_merge_gate(f, tid)
    assert "head" not in a["payload"]
    main_before = f.git("rev-parse", "main").strip()
    f.ok(f.decide(a["id"]))
    assert f.git("rev-parse", "main").strip() == main_before
    assert f.task(tid)["status"] == "review"
    reopened = f.until(lambda: f.approvals("merge"), "the new gate")
    assert len(reopened) == 1 and reopened[0]["payload"]["head"]


# S2: scan the commit that is pinned ----------------------------------------------------------

def test_the_scan_runs_on_the_commit_the_gate_pins(build_flow, monkeypatch):
    f = build_flow
    tid = _to_merge_request(f, _gates_builder(lambda t: t))
    branch = f.task(tid)["branch"]
    before = f.git("rev-parse", f"refs/heads/{branch}").strip()
    real = hygiene.scan
    scanned = []

    def scan_then_a_commit_lands(repo, base, ref, *a, **kw):
        scanned.append(ref)
        out = real(repo, base, ref, *a, **kw)
        commit_in(f.task(tid)["worktree_path"], {"late.py": "x = 1\n"}, "lands after the scan")
        return out

    monkeypatch.setattr(hygiene, "scan", scan_then_a_commit_lands)
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert scanned == [before]
    assert a["payload"]["head"] == before  # the commit that was scanned is the commit that is pinned


# S3: a commit that lands during the merge check ----------------------------------------------

def test_a_commit_that_lands_during_the_merge_check_is_not_in_the_gate(build_flow, monkeypatch):
    f = build_flow
    tid = _to_merge_request(f, _gates_builder(lambda t: t))
    branch = f.task(tid)["branch"]
    before = f.git("rev-parse", f"refs/heads/{branch}").strip()
    real = checks.merged_with_main

    def a_commit_lands(project, task, **kw):
        commit_in(f.task(tid)["worktree_path"], {"late.py": "x = 1\n"}, "lands during the check")
        return real(project, task, **kw)

    monkeypatch.setattr(checks, "merged_with_main", a_commit_lands)
    a = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]
    assert a["payload"]["head"] == before  # the gate is for the commit that was checked
    main_before = f.git("rev-parse", "main").strip()
    monkeypatch.setattr(checks, "merged_with_main", real)
    f.c.app.state.flow.auto_merge_request = True  # the new commit is checked first, then its gate opens
    f.ok(f.decide(a["id"]))  # the branch is ahead of the pin now
    assert f.git("rev-parse", "main").strip() == main_before
    reopened = f.until(lambda: f.approvals("merge"), "the new gate")
    assert len(reopened) == 1 and reopened[0]["payload"]["head"] != before
    assert reopened[0]["payload"]["since_review"]["files"] == ["late.py"]


# S5: replace objects -------------------------------------------------------------------------

def test_git_env_turns_replace_objects_off():
    assert privacy.git_env({"PATH": "/bin"})["GIT_NO_REPLACE_OBJECTS"] == "1"
    assert privacy.git_env({"GIT_NO_REPLACE_OBJECTS": "0"})["GIT_NO_REPLACE_OBJECTS"] == "1"


def _replace_main_head(repo):
    """An agent that can write .git swaps main's head for a commit with other rules."""
    main_head = subprocess.run(["git", "-C", str(repo), "rev-parse", "main"], capture_output=True, text=True,
                               check=True).stdout.strip()
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "other"], check=True)
    commit(repo, {GATES: "lead_role: attacker\n"}, "other rules")
    other = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True,
                           check=True).stdout.strip()
    subprocess.run(["git", "-C", str(repo), "replace", main_head, other], check=True)
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "main"], check=True)


def test_a_replaced_main_head_does_not_change_the_gates_that_are_read(gates_repo):
    subprocess.run(["git", "-C", str(gates_repo), "checkout", "-q", "main"], check=True)
    before = sync.committed_gates(gates_repo, "main")
    assert "lead_role: lead" in before
    _replace_main_head(gates_repo)
    assert sync.committed_gates(gates_repo, "main") == before


def test_a_replaced_commit_does_not_change_the_rules_change_that_is_listed(gates_repo):
    commit(gates_repo, {GATES: "lead_role: other\n"})
    head = subprocess.run(["git", "-C", str(gates_repo), "rev-parse", "HEAD"], capture_output=True, text=True,
                          check=True).stdout.strip()
    main = subprocess.run(["git", "-C", str(gates_repo), "rev-parse", "main"], capture_output=True, text=True,
                          check=True).stdout.strip()
    assert hygiene.gates_changed(str(gates_repo), main, head)
    subprocess.run(["git", "-C", str(gates_repo), "replace", head, main], check=True)  # the branch now looks like main
    assert hygiene.gates_changed(str(gates_repo), main, head)


# S6: one reopened gate -----------------------------------------------------------------------

def test_two_concurrent_reopens_raise_exactly_one_gate(build_flow, monkeypatch):
    f = build_flow
    tid = _to_merge_request(f, _gates_builder(lambda t: t))
    flow = f.c.app.state.flow
    gate = threading.Barrier(2, timeout=10)
    real = hygiene.dependency_files

    def both_have_read_git(*args, **kw):
        out = real(*args, **kw)
        gate.wait()  # both callers have looked at git; neither has written yet
        return out

    monkeypatch.setattr(hygiene, "dependency_files", both_have_read_git)
    errors = []

    def call():
        try:
            with flow.conn() as c:
                flow._reopen_merge(c, "demo", tid, "the branch moved")
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=call) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors, errors
    assert len(f.approvals("merge")) == 1


def test_human_only_still_covers_a_reopened_payload():
    assert human_only("merge", {"reopened": True})
