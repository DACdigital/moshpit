"""A task whose folder has its own git dir: its branch is taken over at a run start and end, and before the reply."""

import asyncio
import json
import subprocess
import sys
import threading

import pytest

from moshpit import sandbox
from moshpit.flow import takeover
from moshpit.integrations import config, review_post, task_push
from moshpit.runs.manager import RunManager
from tests.conftest import run_git
from tests.flow_env import GOOD_ADD, builder, commit_in
from tests.test_flow import manual  # noqa: F401  (fixture)
from tests.test_takeover_points import Task

pytestmark = pytest.mark.skipif(not sandbox.available()[0], reason="no bubblewrap here")


@pytest.fixture
def t(manual):  # noqa: F811
    return Task(manual)


def send_back(t):
    return t.f.c.portal.call(t.flow._send_back, "demo", t.id, "fix it")


def lose_the_task_branch(t):
    run_git(t.folder, "checkout", "-q", "-b", "other")
    run_git(t.folder, "branch", "-q", "-D", f"task/{t.id}")


def rows(t):
    found = t.f.sql("SELECT detail FROM audit_event WHERE action = 'task branch taken over' ORDER BY rowid")
    return [json.loads(r["detail"])["outcome"] for r in found]


def test_the_next_run_starts_with_the_commits_in_the_project(t):
    head = t.commit("more.txt", "more")
    seen = []

    async def look(client, text, tools):
        seen.append(t.in_project())

    t.f.script.on["backend-dev"] = look

    assert send_back(t) == "building"

    t.f.until(lambda: seen, "the worker started")
    assert seen == [head]


def test_the_commits_of_a_run_are_in_the_project_when_it_ends(t):
    head = []

    async def work(client, text, tools):  # no done: no reply, check or review takes the branch over
        commit_in(client.options.cwd, {"late.txt": "late"})
        head.append(run_git(client.options.cwd, "rev-parse", "HEAD"))

    t.f.script.on["backend-dev"] = work
    assert send_back(t) == "building"
    t.f.until(lambda: head, "the worker committed")
    run = t.f.sql("SELECT id FROM run ORDER BY rowid DESC LIMIT 1")[0]["id"]

    t.f.ok(t.f.post(f"/runs/{run}/stop"), 202)

    t.f.until(lambda: t.in_project() == head[0], "the branch was taken over")


def test_a_refused_take_over_keeps_the_start_waiting(t):
    was = t.in_project()
    lose_the_task_branch(t)
    started = []

    async def look(client, text, tools):
        started.append(text)

    t.f.script.on["backend-dev"] = look

    assert send_back(t) == "builder_queued"

    assert not started and t.in_project() == was and rows(t)[-1] == "refused"
    assert [r["kind"] for r in t.f.sql("SELECT kind FROM start_queue")] == ["builder_restart"]


@pytest.mark.parametrize("push_on", [True, False])
def test_a_refused_take_over_at_a_run_end_is_told_as_a_push_that_did_not_happen(t, push_on):
    with t.flow.conn() as c:
        data_dir = config.data_dir_of(c)
    (data_dir / "integrations.yaml").write_text(json.dumps({"demo": {"push": {
        "remote": "git@example.invalid:toy.git", "key": str(data_dir / "key"), "branches": ["task/*"],
        "task_branches": push_on}}}))
    lose_the_task_branch(t)

    t.f.c.portal.call(t.flow._push_task, "demo", t.id, "A-05.1")

    with t.flow.conn() as c:
        told = task_push.not_pushed(c, "demo")
    assert rows(t) == ["refused"]
    if push_on:
        assert [r["id"] for r in told] == [t.id] and "task branch" in told[0]["text"]
    else:
        assert told == [] and t.f.sql("SELECT 1 FROM audit_event WHERE action = ?", task_push.ACTION) == []


def test_a_refused_take_over_is_not_told_after_a_later_run_started(t, monkeypatch):
    with t.flow.conn() as c:
        data_dir = config.data_dir_of(c)
    (data_dir / "integrations.yaml").write_text(json.dumps({"demo": {"push": {
        "remote": "git@example.invalid:toy.git", "key": str(data_dir / "key"), "branches": ["task/*"],
        "task_branches": True}}}))
    monkeypatch.setitem(t.flow.get_mgr().task_run, ("demo", t.id), "A-05.2")
    lose_the_task_branch(t)

    t.f.c.portal.call(t.flow._push_task, "demo", t.id, "A-05.1")

    assert rows(t) == ["refused"]
    assert t.f.sql("SELECT 1 FROM audit_event WHERE action = ?", task_push.ACTION) == []


# the real `_launch_inner` up to past the take-over, started as a run end starts a queued run while the loop closes
LAUNCH_AS_THE_LOOP_CLOSES = """
import asyncio
from unittest.mock import MagicMock
from moshpit.runs import manager

for name in ("resolve_setup", "local_target", "deny_read", "rule_bodies", "extra_read_paths", "commands"):
    setattr(manager, name, MagicMock())
manager.local_target.return_value = None
m = MagicMock(auth_check=False)
m.auth_for.return_value = ("seat", {})
m._load.return_value = ({"repo_path": "."}, {}, {"id": "T-1"}, {"id": "backend-dev"})
real = asyncio.to_thread

async def to_thread(func, *args):
    if func is m._refuse_filters:  # the launch is still under way when the loop closes
        print("taken over", m._take_over.called, flush=True)
        reached.set()
        await asyncio.Event().wait()
    return await real(func, *args)

asyncio.to_thread = to_thread

async def main():
    global reached
    reached = asyncio.Event()

    async def run_that_ends():
        try:
            await asyncio.sleep(60)
        finally:
            launch = asyncio.create_task(manager.RunManager._launch_inner(m, MagicMock(resume_session_id=None, done_only=False, snapshot=None)))
            await asyncio.wait([launch, asyncio.create_task(reached.wait())], return_when=asyncio.FIRST_COMPLETED)

    task = asyncio.create_task(run_that_ends())
    await asyncio.sleep(0)

asyncio.run(main())
"""


def test_a_launch_as_the_loop_closes_leaves_no_thread_that_keeps_the_process():
    done = subprocess.run([sys.executable, "-c", LAUNCH_AS_THE_LOOP_CLOSES], capture_output=True, text=True, timeout=30)

    assert done.returncode == 0, done.stderr
    assert "taken over True" in done.stdout


@pytest.mark.parametrize("lost", [False, True])
def test_a_finding_on_a_file_of_the_task_folder_is_kept_at_done(t, lost):
    data_dir = t.f.c.app.state.runs.data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "integrations.yaml").write_text("demo: {team_findings: {enabled: true}}")
    replies = []

    async def work(client, text, tools):
        if not replies:
            t.commit("brandnew.py", "x = 1\n")
            if lost:
                lose_the_task_branch(t)
            replies.append(await tools.done("fixed", [], [{"fact": "x is 1", "checked": "read", "files": ["brandnew.py"]}]))

    t.f.script.on["backend-dev"] = work

    assert send_back(t) == "building"

    t.f.until(lambda: replies, "done")
    assert "marked ready for review" in replies[0]
    assert ("Team findings were not saved." in replies[0]) is lost
    assert "refused" not in replies[0]
    assert len(t.f.sql("SELECT 1 FROM team_finding")) == (0 if lost else 1)


def test_a_done_cancelled_during_its_take_over_still_goes_on_to_the_checks(t, monkeypatch):
    data_dir = t.f.c.app.state.runs.data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "integrations.yaml").write_text("demo: {team_findings: {enabled: true}}")
    real, real_review = RunManager._take_over, t.flow.on_task_review
    hold, reached, release, went_on, ran = threading.Event(), threading.Event(), threading.Event(), [], []

    def take_over(self, project, task):
        if hold.is_set():
            hold.clear()
            reached.set()
            release.wait(30)
        real(self, project, task)

    async def work(client, text, tools):
        if not ran:
            ran.append(True)
            hold.set()
            done = asyncio.create_task(tools.done("fixed", [], [{"fact": "f", "checked": "c", "files": ["add.py"]}]))
            while not reached.is_set():
                await asyncio.sleep(0.01)
            done.cancel()
            release.set()
            await asyncio.wait([done])

    monkeypatch.setattr(RunManager, "_take_over", take_over)
    monkeypatch.setattr(t.flow, "on_task_review", lambda *a: (went_on.append(a[1]), real_review(*a)))
    t.f.script.on["backend-dev"] = work

    assert send_back(t) == "building"

    t.f.until(lambda: went_on, "the step after done")
    assert went_on == [t.id]


def test_the_take_over_comes_before_the_filter_check_of_a_start(t, monkeypatch):
    real, seen = RunManager._refuse_filters, []

    def check(project, task):
        seen.append(t.in_project())
        real(project, task)

    monkeypatch.setattr(RunManager, "_refuse_filters", staticmethod(check))
    head = t.commit("more.txt", "more")

    assert send_back(t) == "building"

    t.f.until(lambda: len(seen) > 1, "the launch checked the filters")
    assert seen[-1] == head  # the launch's check reads the branch with the folder's commits


@pytest.mark.parametrize("refused", [False, True])
def test_the_fix_reply_names_the_commit_of_the_task_folder(t, monkeypatch, refused):
    with t.flow.conn() as c:
        c.execute("INSERT INTO review_post (project_id, review_uid, task_id, pr, created_at) VALUES ('demo', 'r1', ?, 1, 'now')", (t.id,))
        c.commit()
    said = []
    monkeypatch.setattr(t.flow, "forge_for", lambda project, task: None)
    monkeypatch.setattr(review_post, "reply_fixed", lambda c, pid, tid, sha, *a, **kw: said.append(sha) or {})
    head = t.commit("fix.txt", "fix")
    if refused:
        lose_the_task_branch(t)

    t.f.c.portal.call(t.flow._reply_fixed, "demo", t.id)

    assert said == ([] if refused else [run_git(t.f.repo, "rev-parse", "--short", head)])


def test_a_run_of_a_task_in_a_worktree_takes_nothing_over(manual, monkeypatch):  # noqa: F811
    f = manual
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
    tid = f.plan_and_approve_specs()[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    called = []
    monkeypatch.setattr(takeover, "take_over", lambda *a, **kw: called.append(a))

    f.ok(f.post(f"/tasks/{tid}/assign"), 201)
    f.wait_task(tid, "review")

    assert not called
