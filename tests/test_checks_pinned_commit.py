"""The commit a test result is recorded for comes from moshpit's own refs, never from the agent's worktree.

An agent can repoint `wt/.git` at a repo it made, or move HEAD while its tests run. The sha is resolved before the
run from the main repo, the run sees exactly that sha, and `passing` compares with the branch head resolved the same
way. FAKE repos and a fake runner only."""

import subprocess

import pytest

from moshpit import db, sandbox
from moshpit.flow import checks
from tests.command_store import set_command
from tests.conftest import run_git


class Bus:
    def publish(self, *a, **k):
        pass


@pytest.fixture
def env(tmp_path, repo, conn):
    wt = tmp_path / "wts" / "T-1"
    wt.parent.mkdir()
    run_git(repo, "worktree", "add", "-q", "-b", "task/x", str(wt), "main")
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p',?,'p',?,?)",
                 (db.new_uid(), str(repo), db.now()))
    conn.execute("INSERT INTO task (project_id, id, uid, phase_id, title, status, branch, worktree_path, created_by,"
                 " created_at) VALUES ('p','T-1',?,'ph','t','building','task/x',?,'t',?)",
                 (db.new_uid(), str(wt), db.now()))
    set_command(conn, "test", "fake-test", pid="p")
    project = {"id": "p", "repo_path": str(repo), "main_branch": "main"}
    task = dict(conn.execute("SELECT * FROM task WHERE id='T-1'").fetchone())
    return repo, wt, project, task


def _evil_clone(repo, wt):
    """A bare clone inside the worktree whose HEAD is a commit the branch does not have; its sha."""
    evil = wt / "evil.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(evil)], check=True, capture_output=True)
    forged = run_git(evil, "commit-tree", "-m", "forged", "HEAD^{tree}")
    run_git(evil, "update-ref", "HEAD", forged)
    return evil, forged


def _stored(conn, kind="tests"):
    return conn.execute("SELECT commit_sha FROM test_result WHERE kind = ? ORDER BY rowid DESC", (kind,)).fetchone()[0]


def test_the_recorded_commit_is_the_tested_one_when_the_agent_moves_head_and_repoints_git(env, conn, monkeypatch):
    repo, wt, project, task = env
    tested = run_git(repo, "rev-parse", "refs/heads/task/x")
    seen = {}

    def runner(cmd, **kw):
        cwd = kw["cwd"]
        seen["head"] = subprocess.run(["git", "-C", str(cwd), "rev-parse", "HEAD"], capture_output=True,
                                      text=True).stdout.strip()
        run_git(wt, "commit", "-q", "--allow-empty", "-m", "moved during the run")  # the branch head moves
        evil, _ = _evil_clone(repo, wt)
        (wt / ".git").write_text(f"gitdir: {evil}\n")  # and the worktree now points elsewhere
        return sandbox.RunResult(0, "ok", "")
    monkeypatch.setattr(sandbox, "run_project_command", runner)
    out = checks.run_checks(conn, Bus(), project, task, wt.parent / "data")
    assert out[0]["outcome"] == "pass"
    assert seen["head"] == tested  # the run saw exactly the sha it records
    assert _stored(conn) == tested
    ok, why = checks.passing(conn, project, task)
    assert not ok and "older commit" in why  # the branch head is no longer the tested commit


def test_passing_is_false_for_a_forged_head_in_a_repointed_worktree(env, conn):
    repo, wt, project, task = env
    real = run_git(repo, "rev-parse", "refs/heads/task/x")
    evil, forged = _evil_clone(repo, wt)
    (wt / ".git").write_text(f"gitdir: {evil}\n")
    assert forged != real

    def add(sha):
        conn.execute("DELETE FROM test_result")
        conn.execute("INSERT INTO test_result (project_id, uid, task_id, kind, command, commit_sha, outcome, exit_code,"
                     " log_ref, ran_at) VALUES ('p',?,'T-1','tests','fake-test',?,'pass',0,'l',?)", (db.new_uid(), sha, db.now()))
        conn.commit()
    add(forged)
    assert checks.passing(conn, project, task)[0] is False
    add(real)
    assert checks.passing(conn, project, task) == (True, "")


def test_the_sha_is_resolved_from_the_main_repo_not_the_worktree(env, conn, monkeypatch):
    repo, wt, project, task = env
    evil, forged = _evil_clone(repo, wt)
    (wt / ".git").write_text(f"gitdir: {evil}\n")  # set before the run
    tested = run_git(repo, "rev-parse", "refs/heads/task/x")
    monkeypatch.setattr(sandbox, "run_project_command", lambda cmd, **kw: sandbox.RunResult(0, "ok", ""))
    checks.run_checks(conn, Bus(), project, task, wt.parent / "data")
    assert _stored(conn) == tested != forged


def test_passing_judges_the_commit_the_caller_pinned(env, conn, monkeypatch):
    repo, wt, project, task = env
    monkeypatch.setattr(sandbox, "run_project_command", lambda cmd, **kw: sandbox.RunResult(0, "ok", ""))
    checks.run_checks(conn, Bus(), project, task, wt.parent / "data")
    pinned = _stored(conn)
    run_git(wt, "commit", "-q", "--allow-empty", "-m", "the branch moves on")
    assert checks.passing(conn, project, task, head=pinned) == (True, "")
    ok, why = checks.passing(conn, project, task)
    assert not ok and "older commit" in why
