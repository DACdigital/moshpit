"""A merge git refuses, and the branch cleanup of a merged task that fails: the cause that reaches the stuck task,
the audit row and the reply is the cleaned short reason, never raw git output."""

import json

from tests.conftest import run_git
from tests.decide_failures import db_fails
from tests.flow_env import GOOD_ADD, builder
from tests.test_branch_delete import merged_flow
from tests.test_flow import build_flow, manual  # noqa: F401  (fixtures)

LEAK = "/home/someone/secret-repo"  # a path that is no home on this machine: only a broad scrubber removes it


def _refuse_the_merge_commit(f):
    """A commit-msg hook that refuses the merge commit and prints a repo path on stderr, as git does when it cannot
    write (decide_failures.py injects commit failures the same way, with a real hook). Installed after the build:
    only the merge commit meets it."""
    hook = f.repo / ".git" / "hooks" / "commit-msg"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(f'#!/bin/sh\necho "fatal: unable to write new index file: {LEAK}/.git/index.lock" >&2\nexit 1\n')
    hook.chmod(0o755)


def test_a_merge_git_refuses_leaves_a_cleaned_cause_in_the_audit_row_and_the_reply(manual):
    f = manual
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
    ids = f.plan_and_approve_specs()
    f.until(lambda: f.task(ids[0])["status"] == "ready", "ready")
    f.ok(f.post(f"/tasks/{ids[0]}/assign"), 201)
    f.wait_task(ids[0], "review")
    f.ok(f.post(f"/tasks/{ids[0]}/checks/run"))
    tid = ids[0]
    approval = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]["id"]
    _refuse_the_merge_commit(f)
    m = f.ok(f.decide(approval))["effects"]["merge"]
    assert m["outcome"] == "failed" and m["code"] == "MERGE_FAILED", m
    assert LEAK not in m["message"] and "<path>" in m["message"], m["message"]
    row = f.sql("SELECT detail FROM audit_event WHERE action = 'merge conflict' AND object_id = ?", tid)[0]
    output = json.loads(row["detail"])["output"]
    assert LEAK not in output and "<path>" in output, output
    assert f.task(tid)["status"] == "stuck"
    assert f.git("status", "--porcelain").strip() == ""  # the merge was aborted: the repo is left clean


def test_a_branch_delete_that_cannot_write_its_audit_row_reports_a_cleaned_error(build_flow, data_dir):
    f = build_flow
    db_fails(f, "CREATE TRIGGER zz_branch_audit BEFORE INSERT ON audit_event WHEN NEW.action = 'branch deleted'"
                f" BEGIN SELECT RAISE(ABORT, 'audit is full: cannot write {LEAK}/audit'); END;")
    tid, _branch, _bare, m = merged_flow(f, data_dir, push_on=False)
    assert m["outcome"] == "merged" and f.task(tid)["status"] == "done"
    assert m["branches"]["local"] == "failed"
    err = m["branches"]["error"]
    assert LEAK not in err and "<path>" in err, err


def test_a_remote_delete_that_cannot_write_its_audit_row_reports_a_cleaned_error(build_flow, data_dir):
    f = build_flow
    db_fails(f, "CREATE TRIGGER zz_remote_audit BEFORE INSERT ON audit_event WHEN NEW.action = 'remote branch deleted'"
                f" BEGIN SELECT RAISE(ABORT, 'audit is full: cannot write {LEAK}/audit'); END;")
    tid, branch, bare, m = merged_flow(f, data_dir, push_on=True)
    assert m["outcome"] == "merged" and f.task(tid)["status"] == "done"
    assert m["branches"]["local"] == "deleted" and m["branches"]["remote"] == "failed"
    err = m["branches"]["error"]
    assert LEAK not in err and "<path>" in err, err
    assert branch not in run_git(bare, "branch", "--list", "task/*").split()  # the delete itself worked; its audit row did not