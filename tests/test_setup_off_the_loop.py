"""A run start makes the task folder, with its setup command, off the event loop: the server goes on meanwhile. The
setup command here is a fake that waits until the test lets it end; on the loop it could never be let go."""

import asyncio
import threading

import pytest

from moshpit import sandbox
from moshpit.runs.manager import RunError
from tests.command_store import clear, offer_setting, set_command
from tests.run_env import Env
from tests.waiting import until_async


class Setup:
    """The setup command: it starts, then waits for `end`."""

    def __init__(self, monkeypatch, code=0):
        self.started, self.end, self.code, self.runs = threading.Event(), threading.Event(), code, 0
        monkeypatch.setattr(sandbox, "network_refusal", lambda: None)
        monkeypatch.setattr(sandbox, "run_project_command", self)

    def __call__(self, cmd, **kw):
        assert kw["kind"] == "setup"
        self.runs += 1
        self.started.set()
        ended = self.end.wait(20)
        return sandbox.RunResult(self.code if ended else 99, stderr="no luck")


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    env = Env(tmp_path, repo, monkeypatch)
    set_command(env.conn, "setup", "true")
    yield env
    env.close()


def start(env, tid):
    return asyncio.create_task(env.mgr.start_run("demo", "A-05", tid))


def folder_of(env, tid):
    return env.q("SELECT worktree_path FROM task WHERE project_id='demo' AND id=?", tid)[0]["worktree_path"]


def test_the_server_goes_on_and_a_second_start_is_refused_while_setup_runs(env, monkeypatch):
    setup = Setup(monkeypatch)

    async def go():
        tid = env.task()
        first = start(env, tid)
        await until_async(setup.started.is_set, "setup started")
        assert tid in env.mgr.active_task_ids("demo")
        with pytest.raises(RunError) as again:
            await env.mgr.start_run("demo", "A-05", tid)
        setup.end.set()
        run = await first
        assert again.value.code == "TASK_BUSY" and run["id"] and folder_of(env, tid) and setup.runs == 1

    asyncio.run(go())


def test_a_task_that_changes_while_setup_runs_is_not_started(env, monkeypatch):
    setup = Setup(monkeypatch)

    async def go():
        tid = env.task()
        first = start(env, tid)
        await until_async(setup.started.is_set, "setup started")
        env.conn.execute("UPDATE task SET status = 'stuck' WHERE project_id='demo' AND id=?", (tid,))
        env.conn.commit()
        setup.end.set()
        with pytest.raises(RunError) as refused:
            await first
        assert refused.value.code == "TASK_CHANGED" and folder_of(env, tid)
        assert env.q("SELECT * FROM run") == [] and tid not in env.mgr.active_task_ids("demo")

    asyncio.run(go())


def test_a_cancelled_start_still_records_the_folder(env, monkeypatch):
    setup = Setup(monkeypatch)

    async def go():
        tid = env.task()
        first = start(env, tid)
        await until_async(setup.started.is_set, "setup started")
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert tid in env.mgr.active_task_ids("demo")  # setup still runs
        setup.end.set()
        await until_async(lambda: tid not in env.mgr.active_task_ids("demo"), "the folder is done")
        assert folder_of(env, tid) and env.q("SELECT * FROM run") == []

    asyncio.run(go())


def test_a_failed_setup_refuses_the_start_and_frees_the_task(env, monkeypatch):
    setup = Setup(monkeypatch, code=1)

    async def go():
        tid = env.task()
        setup.end.set()
        with pytest.raises(RunError) as refused:
            await env.mgr.start_run("demo", "A-05", tid)
        assert refused.value.code == "WORKTREE_FAILED" and tid not in env.mgr.active_task_ids("demo")
        assert not folder_of(env, tid)

    asyncio.run(go())


def test_a_setup_command_that_is_not_accepted_still_refuses_the_start(env):
    clear(env.conn, "setup")
    offer_setting(env.conn, "setup", ["true"])

    async def go():
        tid = env.task()
        with pytest.raises(RunError) as refused:
            await env.mgr.start_run("demo", "A-05", tid)
        assert refused.value.status == 409 and not folder_of(env, tid)

    asyncio.run(go())
