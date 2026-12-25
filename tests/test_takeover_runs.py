"""A task whose folder has its own git dir: its branch is taken over at a run start and end, and before the reply."""

import json

import anyio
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


def test_the_take_over_of_a_launch_runs_in_an_anyio_thread(t, monkeypatch):
    real, ran_in = RunManager._take_over, []

    def spy(self, project, task):
        try:
            anyio.from_thread.run_sync(lambda: None)  # reaches the loop from an anyio thread only
            ran_in.append("an anyio thread")
        except RuntimeError:
            ran_in.append("elsewhere")
        real(self, project, task)

    monkeypatch.setattr(RunManager, "_take_over", spy)

    assert send_back(t) == "building"

    t.f.until(lambda: ran_in, "the launch took the branch over")
    assert set(ran_in) == {"an anyio thread"}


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
