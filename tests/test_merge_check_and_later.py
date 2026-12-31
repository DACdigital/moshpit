"""Merge check collisions, and background work that starts after the commit."""

import asyncio
import gc
import sqlite3
import subprocess
import threading
import time

import anyio
import pytest

from moshpit import db, gitsafe, stops
from moshpit.flow import checks, merge, merge_guard
from moshpit.flow.service import FlowService
from moshpit.gates.errors import GateError
from moshpit.runs.manager import RunError
from tests.conftest import run_git
from tests.flow_env import GOOD_ADD
from tests.test_exception_decisions_extra import set_policy
from tests.test_flow import build_flow, build_one, manual  # noqa: F401  (fixtures)
from tests.waiting import WAIT_S, until, until_async


# Merge check collisions ---------------------------------------------------------------------

def _task_in_review(f):
    ids = f.plan_and_approve_specs()
    f.until(lambda: f.task(ids[0])["status"] == "ready", "ready")
    f.ok(f.post(f"/tasks/{ids[0]}/assign"), 201)
    f.wait_task(ids[0], "review")
    f.ok(f.post(f"/tasks/{ids[0]}/checks/run"))
    return ids[0]


def _builder(f):
    from tests.flow_env import builder
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})


def _request(flow, pid, tid, out):
    try:
        with flow.conn() as c:
            out.append(("ok", flow.request_merge(c, pid, tid)))
    except GateError as e:
        out.append(("err", e))


def test_two_concurrent_merge_requests_run_one_check_and_one_gets_409(manual, monkeypatch):
    f = manual
    _builder(f)
    tid = _task_in_review(f)
    flow = f.c.app.state.flow
    calls, started, release = [], threading.Event(), threading.Event()

    def slow(project, task, *, timeout, **kw):
        calls.append(task["id"])
        started.set()
        assert release.wait(10)
        return {"ok": True, "reason": "tests_pass"}

    monkeypatch.setattr(checks, "merged_with_main", slow)
    out: list = []
    first = threading.Thread(target=_request, args=(flow, "demo", tid, out))
    first.start()
    assert started.wait(10)
    _request(flow, "demo", tid, out)  # second request while the first check runs
    release.set()
    first.join(WAIT_S)  # the usual wait (tests/waiting.py)
    kinds = sorted(k for k, _ in out)
    assert kinds == ["err", "ok"] and len(calls) == 1
    err = next(v for k, v in out if k == "err")
    assert err.status == 409 and err.code == "MERGE_CHECK_RUNNING"
    assert ("demo", tid) not in flow.checking  # the guard is released


def test_a_request_with_an_open_merge_gate_returns_that_gate(manual, monkeypatch):
    f = manual
    _builder(f)
    tid = _task_in_review(f)
    calls = []
    real = checks.merged_with_main
    monkeypatch.setattr(checks, "merged_with_main", lambda *a, **k: (calls.append(1), real(*a, **k))[1])
    first = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)
    second = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)
    assert second["approval"]["id"] == first["approval"]["id"] and len(calls) == 1
    assert len(f.approvals("merge")) == 1


def test_scratch_worktrees_are_unique_and_stale_ones_are_cleaned(repo, tmp_path, monkeypatch):
    from moshpit import sandbox  # the sandbox's private /tmp hides the gate file: a test-only wrapper binds it
    real = sandbox.run_project_command
    monkeypatch.setattr(sandbox, "run_project_command", lambda *a, **k: real(*a, **{**k, "ro": [tmp_path]}))
    run_git(repo, "checkout", "-q", "-b", "task-x")
    (repo / "x.txt").write_text("x\n")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "x")
    run_git(repo, "checkout", "-q", "main")
    wts = repo / "wts"
    wts.mkdir()
    task = {"id": "T-1", "branch": "task-x", "worktree_path": str(wts / "T-1")}
    gate = tmp_path / "let-the-checks-end"  # both test commands run until the test creates this file
    project = {"repo_path": str(repo), "main_branch": "main"}
    held = ["sh", "-c", f"while [ ! -e {gate} ]; do sleep 0.02; done"]
    stale = wts / "_merge-T-1-dead"
    stale.mkdir()
    import os
    os.utime(stale, (1_000_000_000, 1_000_000_000))  # a fixed old mtime: the folder is stale, whatever today is
    res, seen = [], []
    ts = [threading.Thread(target=lambda: res.append(checks.merged_with_main(project, task, test=held, timeout=30))) for _ in range(2)]
    for t in ts:
        t.start()
    def no_failed_call():
        """A call that returned an error (for example from `git worktree add`) fails the test at once, with git's text."""
        bad = [(r["reason"], r.get("log_tail")) for r in list(res) if not r["ok"]]
        assert not bad, f"merged_with_main returned ok=False: {bad}"
        return True

    seen = until(lambda: no_failed_call() and len(names := [p.name for p in wts.iterdir() if p.name.startswith("_merge-T-1-")]) == 2
                 and "_merge-T-1-dead" not in names and names, "two scratch worktrees, the stale one gone",
                 observe=lambda: ([p.name for p in wts.iterdir()], [(r["reason"], r.get("log_tail")) for r in res]))
    gate.write_text("go")
    for t in ts:
        t.join(30)
    no_failed_call()
    assert len(res) == 2, f"both calls must have returned: {res}"
    assert len(seen) == 2 and len(set(seen)) == 2 and "_merge-T-1-dead" not in seen
    assert not stale.exists() and not any(wts.iterdir())


def _task_branch(repo):
    run_git(repo, "checkout", "-q", "-b", "task-x")
    (repo / "x.txt").write_text("x\n")
    (repo / "tests" / "acceptance" / "R-1").mkdir(parents=True)
    (repo / "tests" / "acceptance" / "R-1" / "keep").write_text("")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "x")
    run_git(repo, "checkout", "-q", "main")


def test_a_stale_test_scratch_worktree_is_cleaned_and_a_young_one_stays(repo, tmp_path):
    """A crash during the checks leaves `_test-<id>-<hex>` registered. The next check of the task removes it."""
    import os
    _task_branch(repo)
    wts = repo / "wts"
    wts.mkdir()
    stale, young = wts / "_test-T-1-dead", wts / "_test-T-1-live"
    for p in (stale, young):
        run_git(repo, "worktree", "add", "-q", "--detach", str(p), "main")
    old = stale.stat().st_mtime - 10_000  # the directory's own clock, no wall-clock read
    os.utime(stale, (old, old))
    task = {"id": "T-1", "branch": "task-x", "worktree_path": str(wts / "T-1")}
    res = checks.merged_with_main({"repo_path": str(repo), "main_branch": "main"}, task, test=None, timeout=30)
    assert res["ok"], res
    listed = run_git(repo, "worktree", "list")
    assert not stale.exists() and "_test-T-1-dead" not in listed
    assert young.exists() and "_test-T-1-live" in listed


def test_the_acceptance_commit_is_the_merge_recorded_before_any_project_command(repo, tmp_path, monkeypatch):
    """The merge sha is read right after the merge, not from HEAD after the tests ran in the scratch worktree."""
    from moshpit import sandbox
    from moshpit.flow import acceptance
    _task_branch(repo)
    wts = repo / "wts"
    wts.mkdir()
    task = {"id": "T-1", "branch": "task-x", "worktree_path": str(wts / "T-1")}
    heads, seen = [], []

    def tests_that_move_head(cmd, *, cwd, **k):
        heads.append(run_git(cwd, "rev-parse", "HEAD").strip())
        run_git(cwd, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "moved")
        return sandbox.RunResult(0, "ok")

    def fake_acceptance(project, spec, wt, data_dir, *, task_id, commit, timeout):
        seen.append(commit)
        return {"ok": True, "scenarios": [], "log_tail": ""}

    monkeypatch.setattr(sandbox, "run_project_command", tests_that_move_head)
    monkeypatch.setattr(acceptance, "run", fake_acceptance)
    project = {"repo_path": str(repo), "main_branch": "main"}
    res = checks.merged_with_main(project, task, test=["true"], timeout=30,
                                  acceptance_spec={"item": "R-1", "pid": "p"}, data_dir=tmp_path / "data")
    assert res["ok"], res
    assert seen == heads and len(heads) == 1


def test_no_acceptance_is_claimed_when_the_tests_did_not_run(repo, tmp_path):
    """No data dir: nothing ran on the merged code, so the result claims no acceptance lines, own or earlier."""
    _task_branch(repo)
    wts = repo / "wts"
    wts.mkdir()
    task = {"id": "T-1", "branch": "task-x", "worktree_path": str(wts / "T-1")}
    out = checks.merged_with_main({"repo_path": str(repo), "main_branch": "main"}, task, test=None, timeout=30,
                                  acceptance_spec={"item": "R-1", "pid": "p"}, data_dir=None,
                                  earlier=[{"item": "R-0", "scenarios": [{"id": "S1"}]}])
    assert out["ok"], out
    assert "acceptance" not in out


def test_worktree_commands_of_one_repo_never_overlap(repo, tmp_path, monkeypatch):
    """Two checks on one repo: git's add, remove and prune of the worktree list take turns.
    Every worktree command is slowed down, so without the per-repo lock the two checks overlap at once."""
    run_git(repo, "checkout", "-q", "-b", "task-x")
    (repo / "x.txt").write_text("x\n")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "x")
    run_git(repo, "checkout", "-q", "main")
    wts = repo / "wts"
    wts.mkdir()
    task = {"id": "T-1", "branch": "task-x", "worktree_path": str(wts / "T-1")}
    project = {"repo_path": str(repo), "main_branch": "main"}
    real_run = subprocess.run
    guard = threading.Lock()
    state = {"in_flight": 0, "most": 0, "ops": 0}

    def slow_run(cmd, *a, **kw):
        if "worktree" not in cmd:
            return real_run(cmd, *a, **kw)
        with guard:
            state["in_flight"] += 1
            state["ops"] += 1
            state["most"] = max(state["most"], state["in_flight"])
        try:
            time.sleep(0.2)  # noqa: TID251  the window in which the other check's command would run; no assert on it
            return real_run(cmd, *a, **kw)
        finally:
            with guard:
                state["in_flight"] -= 1

    monkeypatch.setattr(gitsafe.subprocess, "run", slow_run)
    res = []
    ts = [threading.Thread(target=lambda: res.append(checks.merged_with_main(project, task, test=None, timeout=30))) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    assert [r["ok"] for r in res] == [True, True]
    assert state["ops"] >= 6 and state["most"] == 1  # prune, add, remove for each check; never two at a time


# Background work after the commit -----------------------------------------------------------

@pytest.fixture
def later_env(tmp_path):
    path = tmp_path / "db" / "l.db"
    db.init_db(path)
    c = db.connect(path)
    c.execute("CREATE TABLE IF NOT EXISTS scratch (n INTEGER)")
    c.commit()
    flow = FlowService(path, None, lambda: None)
    yield flow, c, path
    c.close()


def _in_worker(fn):
    return anyio.to_thread.run_sync(fn)


def test_later_inside_a_write_waits_for_the_commit_without_a_lock_wait(later_env):
    """The coroutine must not start before the commit. It records the write's state where it starts, and its own
    connection has no lock wait (timeout=0), so a start too early is an error, not a wait. No order is asserted
    between the threads: the commit itself starts the coroutine, so the loop may finish it before the worker
    thread resumes - that order between "coro" and "committed" was the flake."""
    flow, c, path = later_env
    started = []

    async def touch_db():
        started.append(c.in_transaction)  # False: the commit closed the write before the coroutine ran
        other = sqlite3.connect(str(path), timeout=0)  # no lock wait at all: a held lock is an error here, at once
        other.execute("INSERT INTO scratch VALUES (2)")
        other.commit()
        other.close()

    def worker():
        c.execute("INSERT INTO scratch VALUES (1)")  # write transaction stays open
        flow._later(touch_db)
        assert not flow.background, "nothing may be spawned while the write is open"
        c.commit()

    async def main():
        await _in_worker(worker)
        await asyncio.wait_for(asyncio.gather(*list(flow.background)), WAIT_S)  # the usual wait (tests/waiting.py)

    asyncio.run(main())
    assert started == [False]  # one start, and it saw the write closed: it started after the commit
    assert db.connect(path).execute("SELECT COUNT(*) FROM scratch").fetchone()[0] == 2  # both writes landed


def test_later_is_dropped_on_rollback(later_env):
    flow, c, _ = later_env
    ran = []

    async def coro():
        ran.append(1)

    async def main():
        def worker():
            c.execute("INSERT INTO scratch VALUES (1)")
            flow._later(coro)
            c.rollback()
            c.commit()
        await _in_worker(worker)
        await asyncio.sleep(0.1)

    asyncio.run(main())
    assert ran == []


def test_later_without_a_transaction_starts_at_once(later_env):
    flow, c, _ = later_env
    ran = []

    async def coro():
        ran.append(1)

    async def main():
        def worker():
            c.execute("SELECT 1")  # a read opens no transaction
            flow._later(coro)
            return len(flow.background) + len(ran)  # a fast task may already be done and gone from background
        n = await _in_worker(worker)
        assert n >= 1  # spawned inside the call, not deferred
        await asyncio.gather(*list(flow.background))

    asyncio.run(main())
    assert ran == [1]


def test_a_failing_callback_does_not_break_the_commit(later_env):
    flow, c, path = later_env
    order = []
    c.execute("INSERT INTO scratch VALUES (1)")
    assert db.after_commit(lambda: 1 / 0)
    assert db.after_commit(lambda: order.append("second"))
    c.commit()
    assert order == ["second"]
    assert db.connect(path).execute("SELECT COUNT(*) FROM scratch").fetchone()[0] == 1


def test_a_rejected_specs_note_is_committed_before_it_is_sent(later_env):
    flow, c, _ = later_env
    got = []
    c.execute("INSERT INTO project (id, uid, name, repo_path, created_at, main_branch) VALUES ('p', 'u', 'P', '/r', 't', 'main')")
    c.commit()  # a rejected spec reads whether the project is autonomous

    async def deliver(pid):
        kept = c.execute("SELECT COUNT(*) FROM held_step WHERE step = 'planner_note'").fetchone()[0]
        got.append((pid, kept, "during" if c.in_transaction else "after"))

    flow.deliver_planner_notes = deliver
    a = {"project_id": "p", "payload": {"item_id": "R-1"}, "task_id": None, "decision_note": "fix it", "id": "AP-1"}

    async def main():
        def worker():
            flow.spec_rejected(c, a)
            assert not c.in_transaction  # no caller of a decision commits after it
        await _in_worker(worker)
        await asyncio.gather(*list(flow.background))

    asyncio.run(main())
    assert got == [("p", 1, "after")]


def test_a_message_to_a_run_waits_for_the_commit(later_env):
    flow, c, _ = later_env
    got = []

    class Mgr:
        async def deliver(self, pid, run_id, text):
            got.append((run_id, c.in_transaction))

    flow.get_mgr = lambda: Mgr()
    a = {"gate": "dependency", "status": "rejected", "run_id": "r1", "project_id": "p", "id": "AP-2",
         "payload": {"package": "left-pad"}, "decision_note": ""}

    async def main():
        def worker():
            c.execute("INSERT INTO scratch VALUES (1)")
            flow.after_decision(c, a)
            assert got == [] and not flow.background
            c.commit()
        await _in_worker(worker)
        await asyncio.gather(*list(flow.background))

    asyncio.run(main())
    assert got == [("r1", False)]


# a step asked for from any thread ---------------------------------------------------------------------------------

async def _plain_thread(fn):
    t = threading.Thread(target=fn)
    t.start()
    await asyncio.to_thread(t.join)


async def _on_the_loop(fn):
    fn()


FROM = {"the loop": _on_the_loop, "a thread of a route": _in_worker, "asyncio.to_thread": asyncio.to_thread,
        "a thread of its own": _plain_thread}


@pytest.mark.parametrize("in_a_write", [False, True])
@pytest.mark.parametrize("run_from", FROM.values(), ids=FROM)
def test_later_starts_the_step_once_from_every_thread(later_env, run_from, in_a_write):
    flow, _, path = later_env
    ran = []

    async def step(pid):
        ran.append((pid, stops.decided(-1)))

    async def first():
        """The app has run a background step before, as it does at its start."""

    def ask():
        c = db.connect(path)
        with stops.decision(7):
            if in_a_write:
                c.execute("INSERT INTO scratch VALUES (1)")
            flow._later(step, "p")
            c.commit()
        c.close()

    async def main():
        flow._later(first)
        await run_from(ask)
        async with asyncio.timeout(5):
            while flow.background or not ran:
                await asyncio.sleep(0.01)

    asyncio.run(main(), debug=True)  # debug: a loop that is called from a wrong thread says so
    assert ran == [("p", 7)]  # and it keeps the decision it was made in


@pytest.mark.parametrize("run_from", FROM.values(), ids=FROM)
@pytest.mark.parametrize(("error", "kept", "logged"), [
    (RunError(409, stops.STOPPED, "stopped"), [("p", "step", '["p"]')], []),
    (ValueError("x"), [], ["background step step failed"]),
], ids=["refused by a stop", "failed"])
def test_a_step_that_did_not_work_is_kept_or_logged_from_every_thread(later_env, caplog, run_from, error, kept, logged):
    flow, c, _ = later_env
    c.execute("INSERT INTO project (id, uid, name, repo_path, created_at, main_branch) VALUES ('p', 'u', 'P', '/r', 't', 'main')")
    c.commit()
    ran = []

    async def step(pid):
        ran.append(pid)
        raise error

    async def main():
        flow._later(asyncio.sleep, 0)
        await run_from(lambda: flow._later(step, "p"))
        async with asyncio.timeout(5):
            while flow.background or not ran:
                await asyncio.sleep(0.01)

    asyncio.run(main())
    assert [tuple(r) for r in c.execute("SELECT project_id, step, args FROM held_step")] == kept
    assert [r.getMessage() for r in caplog.records if r.name.startswith("moshpit")] == logged


def test_a_step_without_a_server_is_dropped_quietly(later_env, caplog, recwarn):
    flow, _, _ = later_env

    async def step(pid):
        raise AssertionError("never")
    flow._later(step, "p")
    gc.collect()
    assert not flow.background and caplog.records == [] and [str(w.message) for w in recwarn] == []


@pytest.mark.parametrize("args", [("p",), ()], ids=["with a project", "without arguments"])
def test_a_step_after_the_end_of_the_server_is_in_the_log(later_env, caplog, recwarn, args):
    flow, _, _ = later_env

    async def step(pid=None):
        raise AssertionError("never")

    async def main():
        flow._later(asyncio.sleep, 0)
        await until_async(lambda: not flow.background, what="the background step ran")
    asyncio.run(main())
    flow._later(step, *args)
    gc.collect()
    assert [str(w.message) for w in recwarn] == []
    assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == [
        "the background step step was not started: the server has stopped"]


def test_a_merge_that_a_rule_approved_and_git_refused_goes_back_to_the_builder(build_flow, monkeypatch):  # noqa: F811
    """The approving review asks for the merge in a thread, and the rule approves it there."""
    f = build_flow
    f.c.app.state.flow.auto_merge_request = True
    set_policy(f, merge_mode="auto")
    asked = []

    def refused(*a, **k):
        asked.append(1)
        raise merge_guard.MoshpitPaths(409, "MERGE_MOSHPIT_PATHS", "The branch changes a path of moshpit.")
    monkeypatch.setattr(merge, "merge_task", refused)

    async def reviewer(client, text, tools):
        await tools.review_report("approve", "ok", [])
    f.script.on["reviewer"] = reviewer
    tid = build_one(f)[0]
    f.until(lambda: asked, "the merge was tried")
    f.until(lambda: f.sql("SELECT 1 FROM audit_event WHERE action = 'changed task status' AND object_id = ?"
                          " AND json_extract(detail, '$.from') = 'review'", tid), "the task goes back to the builder")
