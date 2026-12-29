"""The check runs the accepted setup command in its own fresh checkout, then the tests there. A failed setup is its
own result: no test result, the task is stuck, no builder run. Real bubblewrap and kernel; no network is used."""

import asyncio
import functools
import os
import shlex
import stat
from types import SimpleNamespace

import pytest

from moshpit import sandbox, setup_guard
from moshpit.flow import checks, retry
from moshpit.gates.errors import GateError
from moshpit.runs.manager import _Tools
from tests.command_store import clear, offer_setting, set_command
from tests.conftest import run_git
from tests.flow_env import GOOD_ADD, builder, make_api
from tests.test_checks_pinned_commit import Bus, env  # noqa: F401 - a fixture

REFUSED = setup_guard.refusal() if sandbox.available()[0] else sandbox.available()[1]
pytestmark = pytest.mark.skipif(REFUSED is not None, reason=str(REFUSED))

# The setup command leaves a file behind, as an install does; the test command fails without it.
INSTALL = shlex.join(["python3", "-c", "open('installed.txt', 'w').write('x')"])
NEEDS_INSTALL = shlex.join(["python3", "-c", "open('installed.txt').read()"])
FAILS = shlex.join(["python3", "-c", "print('registry says no'); raise SystemExit(3)"])
# Passes in the builder's task folder and fails in the checkout of the check.
FAILS_IN_CHECK = shlex.join(["python3", "-c", "import os; raise SystemExit(3 if '_test-' in os.getcwd() else 0)"])


def run(env, conn, setup, test=NEEDS_INSTALL):
    repo, wt, project, task = env
    set_command(conn, "setup", setup, pid="p")
    set_command(conn, "test", test, pid="p")
    return checks.run_checks(conn, Bus(), project, task, wt.parent / "data")


def test_the_check_runs_setup_in_its_checkout_before_the_tests(env, conn):
    assert [r["outcome"] for r in run(env, conn, INSTALL)] == ["pass"]
    assert not (env[1] / "installed.txt").exists()  # the task folder was not installed into


def test_a_failed_setup_is_refused_with_a_log_and_stores_no_test_result(env, conn):
    with pytest.raises(GateError) as e:
        run(env, conn, FAILS)
    assert e.value.code == "SETUP_FAILED"
    assert "setup command failed (3" in e.value.message and "registry says no" not in e.value.message
    assert conn.execute("SELECT COUNT(*) FROM test_result").fetchone()[0] == 0
    log = next((env[1].parent / "data" / "tests" / "T-1").glob("*-setup.log"))
    assert "registry says no" in log.read_text()
    assert not list(env[1].parent.glob("_test-*"))


def test_a_failed_setup_in_the_review_step_stops_the_task_without_a_builder_run(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.sign_discovery()
        f.approve_design()
        prompts = []
        good = builder({"add.py": "def add(a, b):\n    return a + b\n"})

        async def build(c, text, tools):
            prompts.append(text)
            await good(c, text, tools)

        f.script.on["backend-dev"] = build
        tid = f.plan_and_approve_specs()[0]
        pid = f.sql("SELECT id FROM project")[0]["id"]
        with f.c.app.state.flow.conn() as c:
            set_command(c, "setup", FAILS_IN_CHECK, pid=pid)
        f.until(lambda: f.task(tid)["status"] == "ready", "ready")
        f.ok(f.post("/build/dispatch"))
        f.until(lambda: f.task(tid)["status"] == "stuck", "stuck after the setup failed")
        assert len(prompts) == 1  # not sent back: no code of the builder was tested
        assert f.get(f"/tasks/{tid}/checks").json()["results"] == []
        acts = [a for a in f.get("/audit", params={"limit": 200}).json()["items"] if a["action"] == "review step failed"]
        assert len(acts) == 1 and acts[0]["detail"]["code"] == "SETUP_FAILED"


FAILS_IN_MERGE_CHECK = shlex.join(["python3", "-c", "import os; print('registry', 'says no'); "
                                   "raise SystemExit(3 if '_merge-' in os.getcwd() else 0)"])


def test_a_failed_setup_in_the_merge_check_stops_the_task_without_a_builder_run(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch, auto_merge_request=True)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.sign_discovery()
        f.approve_design()
        prompts = []
        good = builder({"add.py": GOOD_ADD})

        async def build(c, text, tools):
            prompts.append(text)
            await good(c, text, tools)

        async def reviewer(c, text, tools):
            await tools.review_report("approve", "ok", [])

        f.script.on["backend-dev"] = build
        f.script.on["reviewer"] = reviewer
        tid = f.plan_and_approve_specs()[0]
        pid = f.sql("SELECT id FROM project")[0]["id"]
        with f.c.app.state.flow.conn() as c:
            set_command(c, "setup", FAILS_IN_MERGE_CHECK, pid=pid)
        f.until(lambda: f.task(tid)["status"] == "ready", "ready")
        f.ok(f.post("/build/dispatch"))
        f.until(lambda: f.task(tid)["status"] == "stuck", "stuck after the setup failed")
        assert len(prompts) == 1 and f.approvals("merge") == []
        acts = f.get("/audit", params={"limit": 200}).json()["items"]
        failed = [a for a in acts if a["action"] == "merge request failed"]
        assert len(failed) == 1 and failed[0]["detail"]["code"] == "SETUP_FAILED"
        assert "registry says no" not in str(acts)
        log = next((tmp_path / "data" / "tests" / tid).glob("*-setup.log"))
        assert "registry says no" in log.read_text()


def test_the_merge_check_runs_setup_after_the_merge_and_before_the_tests(env, conn):
    repo, wt, project, task = env
    out = checks.merged_with_main(project, task, test=shlex.split(NEEDS_INSTALL), setup=shlex.split(INSTALL),
                                  data_dir=wt.parent / "data")
    assert out["ok"] and out["reason"] == "tests_pass"


def test_the_lead_sends_a_task_whose_setup_failed_to_the_builder_twice_at_most(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.sign_discovery()
        f.approve_design()
        prompts = []

        async def build(c, text, tools):
            prompts.append(text)
            await builder({"add.py": GOOD_ADD + f"# try {len(prompts)}\n"})(c, text, tools)

        f.script.on["backend-dev"] = build
        tid = f.plan_and_approve_specs()[0]
        pid = f.sql("SELECT id FROM project")[0]["id"]
        with f.c.app.state.flow.conn() as c:
            set_command(c, "setup", FAILS_IN_CHECK, pid=pid)
        told = []

        async def ask_lead(project, text):
            told.append(text)
            return False
        monkeypatch.setattr(f.c.app.state.flow, "_ask_lead", ask_lead)
        f.until(lambda: f.task(tid)["status"] == "ready", "ready")
        f.ok(f.post("/build/dispatch"))

        def send():
            return f.c.portal.call(functools.partial(f.c.app.state.flow.retry_review, pid, tid, by="lead",
                                                     to_builder=True))
        for n in (2, 3):
            f.until(lambda: f.task(tid)["status"] == "stuck", "stuck after the setup failed")
            send()
            f.until(lambda: len(prompts) == n, "the builder started again")
        assert "setup command failed (3" in prompts[1] and "was sent back to you" in prompts[1]
        f.until(lambda: f.task(tid)["status"] == "stuck", "stuck a third time")
        with pytest.raises(GateError) as e:
            send()
        assert e.value.code == "RETRY_LIMIT" and len(prompts) == 3
        stuck = [t for t in told if f"{tid} is stuck" in t]
        assert len(stuck) == 3 and "moshpit_send_to_builder" in stuck[0]  # once for each time it stopped


def test_only_a_failed_setup_is_sent_to_the_builder(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.sign_discovery()
        f.approve_design()

        async def reviewer(c, text, tools):
            raise RuntimeError("the reviewer crashes")

        refused = []

        async def build(c, text, tools):
            try:
                await tools.send_to_builder("T-1")
            except PermissionError as e:  # the lead only
                refused.append(str(e))
            await builder({"add.py": GOOD_ADD})(c, text, tools)

        f.script.on["backend-dev"] = build
        f.script.on["reviewer"] = reviewer
        tid = f.plan_and_approve_specs()[0]
        pid = f.sql("SELECT id FROM project")[0]["id"]
        f.until(lambda: f.task(tid)["status"] == "ready", "ready")
        f.ok(f.post("/build/dispatch"))
        f.until(lambda: f.task(tid)["status"] == "stuck", "stuck after the reviewer crashed")
        with pytest.raises(GateError) as e:
            f.c.portal.call(functools.partial(f.c.app.state.flow.retry_review, pid, tid, by="lead", to_builder=True))
        assert e.value.code == "NOT_A_SETUP_FAILURE" and f.task(tid)["status"] == "stuck"
        assert len(refused) == 1


def test_a_failed_setup_whose_log_cannot_be_saved_is_still_refused_as_one(env, conn):
    data = env[1].parent / "data"
    data.mkdir()
    (data / "tests").write_text("a file in place of the folder")
    with pytest.raises(GateError) as e:
        run(env, conn, FAILS)
    assert e.value.code == "SETUP_FAILED" and "its log could not be saved" in e.value.message


@pytest.mark.parametrize("name, age", [("_merge-T-1-running", 310 + 100), ("_test-T-1-running", 2 * 310 + 100),
                                       ("_merge-T-1-late", 10 + 1800 + 300 + 2 * 900 - 100)])  # a setup of an earlier item ran late
def test_a_checkout_still_in_its_setup_is_not_cleared_away_as_left_over(env, conn, name, age):
    repo, wt, project, task = env
    other = wt.parent / name  # of a check that runs now: older than its tests may take, younger than setup plus tests
    run_git(repo, "worktree", "add", "-q", "--detach", str(other), "main")
    then = other.stat().st_mtime - age  # just made, so its own time is now
    os.utime(other, (then, then))
    assert checks.merged_with_main(project, task, test=["true"], timeout=10, data_dir=wt.parent / "data")["ok"]
    assert other.is_dir()


@pytest.mark.parametrize("limit, said", [("unavailable", "setup command did not run: the why"),
                                         ("timeout", "setup command stopped: the why")])
def test_a_setup_that_did_not_run_to_its_end_is_a_failed_setup(env, conn, monkeypatch, limit, said):
    monkeypatch.setattr(sandbox, "run_project_command",
                        lambda cmd, **kw: sandbox.RunResult(None, limit=limit, reason="the why"))
    with pytest.raises(GateError) as e:
        run(env, conn, INSTALL)
    assert e.value.code == "SETUP_FAILED" and said in e.value.message


def stuck_in_the_merge_check(f, prompts):
    """A task with an approved review whose setup then failed in the merge check. Returns (task, project, reviews)."""
    f.ok(f.c.post("/v1/projects", json={"name": "Demo", "repo_path": str(f.repo)}), 201)
    f.sign_discovery()
    f.approve_design()
    reviews = []

    async def build(c, text, tools):
        prompts.append(text)
        await builder({"add.py": GOOD_ADD + f"# try {len(prompts)}\n"})(c, text, tools)

    async def reviewer(c, text, tools):
        reviews.append(text)
        await tools.review_report("approve", "ok", [])

    f.script.on["backend-dev"] = build
    f.script.on["reviewer"] = reviewer
    tid = f.plan_and_approve_specs()[0]
    pid = f.sql("SELECT id FROM project")[0]["id"]
    with f.c.app.state.flow.conn() as c:
        set_command(c, "setup", FAILS_IN_MERGE_CHECK, pid=pid)
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: f.task(tid)["status"] == "stuck", "stuck after the setup failed")
    return tid, pid, reviews


def give_back(f, pid, tid):
    return f.c.portal.call(functools.partial(f.c.app.state.flow.retry_review, pid, tid, by="lead", to_builder=True))


def test_a_task_given_back_after_the_merge_check_is_reviewed_again(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch, auto_merge_request=True)
    with client:
        prompts = []
        tid, pid, reviews = stuck_in_the_merge_check(f, prompts)
        assert len(reviews) == 1
        with f.c.app.state.flow.conn() as c:
            set_command(c, "setup", "true", pid=pid)
        assert give_back(f, pid, tid)["status"] == "building"
        f.until(lambda: f.approvals("merge"), "the merge gate")
        assert len(prompts) == 2 and len(reviews) == 2  # the approval of the old commit does not count


def test_a_task_that_cannot_go_back_to_its_builder_says_it_stays_stuck(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch, auto_merge_request=True)
    with client:
        prompts = []
        tid, pid, _ = stuck_in_the_merge_check(f, prompts)
        f.c.app.state.flow.max_test_failures = 0  # as after the last failed test run it may have
        assert give_back(f, pid, tid)["status"] == "stuck" and len(prompts) == 1
        assert f.task(tid)["status"] == "stuck"


def test_a_retry_waits_for_the_setup_command_to_be_accepted_and_does_not_count(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch, auto_merge_request=True)
    with client:
        tid, pid, _ = stuck_in_the_merge_check(f, [])
        with f.c.app.state.flow.conn() as c:
            clear(c, "setup", pid=pid)
            offer_setting(c, "setup", "true", pid=pid)
        with pytest.raises(GateError) as e:
            give_back(f, pid, tid)
        assert e.value.code == "COMMAND_NOT_ACCEPTED" and f.task(tid)["status"] == "stuck"
        with f.c.app.state.flow.conn() as c:
            assert retry.lead_retries(c, pid, tid) == 0


@pytest.mark.parametrize("status, said", [("building", "is back with its builder"), ("stuck", "stays stuck")])
def test_the_lead_is_told_where_the_task_went(status, said):
    async def retry_review(*args, **kw):
        return {"status": status}

    tools = SimpleNamespace(_lead_only=lambda: None, _flow=lambda: SimpleNamespace(retry_review=retry_review),
                            lv=SimpleNamespace(project_id="demo", agent_id="A-01"))
    assert said in asyncio.run(_Tools.send_to_builder(tools, "T-1"))


@pytest.mark.parametrize("check", ["task", "merge"])
def test_a_check_folder_with_read_only_folders_is_gone_after_the_check(env, conn, check):
    repo, away, project, task = env
    wt = repo / ".worktrees" / "T-1"  # inside the repo, as in a project: nothing outside it is removed
    wt.parent.mkdir(exist_ok=True)
    run_git(repo, "worktree", "move", str(away), str(wt))
    task["worktree_path"] = str(wt)
    env = (repo, wt, project, task)
    outside = wt.parent / "outside"
    outside.mkdir(mode=0o500)
    locks = shlex.join(["python3", "-c", "import os; os.makedirs('ro/deep'); open('ro/deep/f', 'w').close(); "
                        f"os.symlink({str(outside)!r}, 'ro/out'); os.chmod('ro/deep', 0); os.chmod('ro', 0o500)"])
    if check == "task":
        assert [r["outcome"] for r in run(env, conn, locks, test="true")] == ["pass"]
    else:
        assert checks.merged_with_main(project, task, test=["true"], setup=shlex.split(locks),
                                       data_dir=wt.parent / "data")["ok"]
    assert not list(wt.parent.glob("_test-*")) and not list(wt.parent.glob("_merge-*"))
    assert stat.S_IMODE(outside.stat().st_mode) == 0o500  # a link is removed, not followed
