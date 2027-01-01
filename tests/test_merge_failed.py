"""A merge git refuses, a discovery step that fails, and the branch cleanup of a merged task that fails: the cause that
reaches the stuck task, the audit row and the reply is the cleaned short reason, never raw output."""

import json
import subprocess

import pytest

from tests.conftest import run_git
from tests.decide_failures import db_fails
from tests.flow_env import BAD_ADD, GOOD_ADD, builder, main_counts_as_checked, noop
from tests.test_branch_delete import merged_flow
from tests.test_flow import build_flow, build_one, flow, manual  # noqa: F401  (fixtures and helper)

LEAK = "/home/someone/secret-repo"  # a path that is no home on this machine: only a broad scrubber removes it


def _refuse_the_merge_commit(f):
    """A commit-msg hook that refuses the merge commit and prints a repo path on stderr, as git does when it cannot
    write (decide_failures.py injects commit failures the same way, with a real hook). Installed after the build:
    only the merge commit meets it."""
    hook = f.repo / ".git" / "hooks" / "commit-msg"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(f'#!/bin/sh\necho "fatal: unable to write new index file: {LEAK}/.git/index.lock" >&2\nexit 1\n')
    hook.chmod(0o755)


def _merge_request(f, tmp):
    """The merged_flow steps up to the open merge request: one task in review, its branch pushed to a bare remote."""
    async def reviewer(client, text, tools):
        await tools.review_report("approve", "ok", [])

    f.script.on["reviewer"] = reviewer
    tid = build_one(f)[0]
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "review")
    bare = tmp / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    run_git(f.repo, "remote", "add", "origin", str(bare))
    run_git(f.repo, "push", "-q", "origin", f.task(tid)["branch"])
    res = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)
    return tid, res


@pytest.mark.usefixtures("repo_hooks_run")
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


@pytest.mark.usefixtures("repo_hooks_run")
def test_a_commit_msg_hook_that_prints_a_blank_line_first_still_names_the_reason(build_flow, data_dir):
    f = build_flow
    tid, res = _merge_request(f, data_dir)
    hook = f.repo / ".git" / "hooks" / "commit-msg"  # installed after the build: only the merge commit meets it
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text('#!/bin/sh\necho ""\necho "merge rejected: release note missing"\nexit 1\n')
    hook.chmod(0o755)
    d = f.ok(f.decide(res["approval"]["id"]))
    m = d["effects"]["merge"]
    assert m["outcome"] == "failed" and m["code"] == "MERGE_FAILED", m
    assert "merge rejected: release note missing" in m["message"], m["message"]  # a blank first line is no longer the cause
    row = f.sql("SELECT detail FROM audit_event WHERE action = 'merge conflict' AND object_id = ?", tid)[0]
    output = json.loads(row["detail"])["output"]
    assert output == "merge rejected: release note missing", output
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


def test_a_remote_delete_that_cannot_write_its_audit_row_is_still_reported_as_deleted(build_flow, data_dir):
    f = build_flow
    db_fails(f, "CREATE TRIGGER zz_remote_audit BEFORE INSERT ON audit_event WHEN NEW.action = 'remote branch deleted'"
                f" BEGIN SELECT RAISE(ABORT, 'audit is full: cannot write {LEAK}/audit'); END;")
    tid, branch, bare, m = merged_flow(f, data_dir, push_on=True)
    assert m["outcome"] == "merged" and f.task(tid)["status"] == "done"
    assert m["branches"] == {"local": "deleted", "remote": "deleted"} and LEAK not in json.dumps(m)
    assert branch not in run_git(bare, "branch", "--list", "task/*").split()  # the delete itself worked; its audit row did not


def test_a_branch_delete_refused_because_a_second_worktree_holds_it_leaves_no_path_in_the_audit_row(build_flow, data_dir):
    f = build_flow
    tid, res = _merge_request(f, data_dir)
    branch = f.task(tid)["branch"]
    second = data_dir / "second-worktree"
    run_git(f.repo, "worktree", "add", "--force", str(second), branch)  # git will not delete a branch a worktree holds
    d = f.ok(f.decide(res["approval"]["id"]))
    m = d["effects"]["merge"]
    assert m["outcome"] == "merged" and f.task(tid)["status"] == "done", m
    assert m["branches"] == {"local": "failed"}, m["branches"]
    assert branch in run_git(f.repo, "branch", "--list", "task/*").split()  # the branch is kept
    row = f.sql("SELECT detail FROM audit_event WHERE action = 'branch delete failed' AND object_id = ?", branch)[0]
    output = json.loads(row["detail"])["output"]
    assert "second-worktree" not in output and "<path>" in output, output


def test_a_real_merge_conflict_names_the_conflict_line_in_the_audit_row(build_flow, data_dir):
    f = build_flow
    tid, res = _merge_request(f, data_dir)
    (f.repo / "add.py").write_text(BAD_ADD)  # main's own version of the file the task branch adds: a real conflict
    f.git("add", "add.py")
    f.git("commit", "-q", "-m", "main's own add.py")
    main_counts_as_checked(f, res["approval"]["id"])
    d = f.ok(f.decide(res["approval"]["id"]))
    m = d["effects"]["merge"]
    assert m["outcome"] == "conflict" and m["files"] == ["add.py"], m
    assert f.task(tid)["status"] == "stuck"
    row = f.sql("SELECT detail FROM audit_event WHERE action = 'merge conflict' AND object_id = ?", tid)[0]
    detail = json.loads(row["detail"])
    assert detail["output"].startswith("CONFLICT") and "add.py" in detail["output"], detail["output"]
    assert f.git("status", "--porcelain").strip() == ""  # the merge was aborted: the repo is left clean


def test_rerere_enabled_a_real_conflict_still_names_the_conflict_line_in_the_audit_row(build_flow, data_dir):
    f = build_flow
    tid, res = _merge_request(f, data_dir)
    f.git("config", "rerere.enabled", "true")  # rerere records the preimage on stderr; the CONFLICT line is on stdout
    (f.repo / "add.py").write_text(BAD_ADD)  # main's own version of the file the task branch adds: a real conflict
    f.git("add", "add.py")
    f.git("commit", "-q", "-m", "main's own add.py")
    main_counts_as_checked(f, res["approval"]["id"])
    d = f.ok(f.decide(res["approval"]["id"]))
    m = d["effects"]["merge"]
    assert m["outcome"] == "conflict" and m["files"] == ["add.py"], m
    row = f.sql("SELECT detail FROM audit_event WHERE action = 'merge conflict' AND object_id = ?", tid)[0]
    detail = json.loads(row["detail"])
    assert detail["output"].startswith("CONFLICT") and "add.py" in detail["output"], detail["output"]  # not the rerere note
    assert f.task(tid)["status"] == "stuck"
    assert f.git("status", "--porcelain").strip() == ""  # the merge was aborted: the repo is left clean


def test_a_merge_with_an_untracked_file_in_the_way_reports_why_it_was_refused_with_no_path(build_flow, data_dir):
    f = build_flow
    tid, res = _merge_request(f, data_dir)
    (f.repo / "add.py").write_text("an untracked local version\n")  # the merge would overwrite it
    d = f.ok(f.decide(res["approval"]["id"]))
    m = d["effects"]["merge"]
    assert m["outcome"] == "failed" and m["code"] == "MERGE_BLOCKED", m
    assert "files that git does not track" in m["message"] and "add.py" in m["message"], m["message"]
    assert str(f.repo) not in m["message"], m["message"]
    row = f.sql("SELECT detail FROM audit_event WHERE action = 'merge refused' AND object_id = ?", tid)[0]
    reason = json.loads(row["detail"])["reason"]
    assert "files that git does not track" in reason and "add.py" in reason, reason
    assert str(f.repo) not in reason, reason
    assert f.task(tid)["status"] == "review"  # the person moves the file and retries
    assert (f.repo / "add.py").read_text() == "an untracked local version\n"
    assert f.git("status", "--porcelain", "--untracked-files=no").strip() == ""  # nothing merged: tracked files untouched


def test_a_discovery_step_that_fails_leaves_no_path_in_its_audit_row(flow):
    f = flow
    for role in ("analyst", "architect"):
        f.script.on[role] = noop
    f.ok(f.post("/discovery/messages", {"text": "A tiny add function."}), 202)
    f.until(lambda: f.sql("SELECT count(*) AS n FROM run_event WHERE project_id = 'demo' AND kind = 'turn_end'")[0]["n"] >= 2,
            "discovery turns end")
    db_fails(f, "CREATE TRIGGER zz_agent_write BEFORE UPDATE ON agent WHEN NEW.status = 'running'"
                f" BEGIN SELECT RAISE(ABORT, 'agent store is full: cannot write {LEAK}/agent'); END;")
    f.ok(f.post("/discovery/messages", {"text": "A second message."}), 202)
    rows = f.until(lambda: f.sql("SELECT detail FROM audit_event WHERE action = 'send message failed'"),
                   "send message failure")
    err = json.loads(rows[0]["detail"])["error"]
    assert LEAK not in err and "<path>" in err, err
    assert "agent store is full" in err, err  # the cleaned text still says why the step failed