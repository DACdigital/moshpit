"""A run's browser session ends with the run, before the run counts as finished (runs/manager.py)."""

import asyncio
import threading

import pytest

from moshpit.runs import browsers
from moshpit.runs.manager import RunError
from moshpit.workers import runspace
from moshpit.worktree import review_key
from tests import command_store
from tests.fakes import init_msg, result_msg
from tests.run_env import Env
from tests.test_browsers import URL, Fake, World


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    yield e
    e.close()


def unended(tmp_path, folder: str) -> World:
    """A browser session of an ended run in `folder` that is not seen to end, until the test lets it."""
    world = World(tmp_path / "unended")
    world.accept()
    world.task = browsers.Task("demo", str(world.repo), folder, ())
    world.call()
    world.started[0].ends = False
    assert world.pool.end(("demo", "A-05.1")) is False
    return world


class Takes:
    """Stands for the flow at a start: it says what the manager took over."""

    def __init__(self):
        self.taken = []

    def _take_over(self, conn, project, tid):
        self.taken.append(tid)

    def builder_starts(self, *args):
        pass


def hang():
    async def behavior(client, text):
        yield init_msg()
        await client._gate.wait()
        yield result_msg(subtype="error_during_execution", is_error=True)
    return behavior


def with_browser(env) -> list[Fake]:
    """The project is set up for a browser, and a fake session stands for it."""
    started: list[Fake] = []
    env.mgr.browsers = browsers.Browsers(env.mgr._db, start=lambda *a, **kw: Fake(started, *a, **kw))
    command_store.set_command(env.conn, "mobile_start", "npm start -- {port}")
    path = env.repo / ".moshpit" / "project.yaml"
    path.write_text(path.read_text() + f"\nmobile_check:\n  url: '{URL}'\n")
    return started


async def a_run_with_a_browser(env, started, tid=None):
    r = await env.mgr.start_run("demo", "A-05", tid or env.task())
    key = ("demo", r["id"])
    await env.until(lambda: key in env.mgr.live and env.mgr.live[key].handle)
    env.mgr.browser_call(key, "read")
    return key


def test_a_runs_browser_runs_its_folder_with_what_it_may_not_read(env):
    env.sdk.behavior = hang()
    started = with_browser(env)

    async def go():
        key = await a_run_with_a_browser(env, started)
        spec = env.mgr.live[key].spec
        [session] = started
        assert session.kw["cwd"] == spec.workdir != str(env.repo)
        assert session.kw["app_hide"] == spec.deny_read and spec.deny_read
        assert session.kw["repo"] == spec.repo
        await env.mgr.stop_all()

    asyncio.run(go())


def test_a_run_that_is_not_live_and_a_run_without_a_task_have_no_browser(env):
    with_browser(env)
    with pytest.raises(browsers.NoBrowser, match="not running"):
        env.mgr.browser_call(("demo", "A-05.9"), "read")


@pytest.mark.parametrize("end", ["stop", "stop_all", "kill_all"])
def test_the_session_ends_before_the_run_counts_as_finished(env, end):
    env.sdk.behavior = hang()
    started = with_browser(env)
    closing, go_on = threading.Event(), threading.Event()

    async def go():
        key = await a_run_with_a_browser(env, started)
        session = started[0]

        def close():
            closing.set()
            go_on.wait(30)
            session.closed += 1
            return True

        session.close = close
        ending = asyncio.create_task(
            env.mgr.stop(*key) if end == "stop" else env.mgr.stop_all() if end == "stop_all" else env.mgr.kill_all())
        await env.until(closing.is_set)
        await env.settle()
        assert env.run(key[1])["status"] == "running"
        go_on.set()
        await ending
        await env.until(lambda: env.run(key[1])["status"] != "running")
        assert session.closed

    asyncio.run(go())


def test_a_run_whose_browser_does_not_end_failed_and_holds_its_folder(env):
    env.sdk.behavior = hang()
    started = with_browser(env)

    async def go():
        tid = env.task()
        key = await a_run_with_a_browser(env, started, tid)
        folder = env.mgr.live[key].spec.workdir
        started[0].ends = False
        await env.mgr.stop(*key, by_moshpit=True)  # a person's stop would hold the work itself
        await env.until(lambda: env.run(key[1])["status"] != "running")
        assert (env.run(key[1])["status"], env.run(key[1])["exit_reason"]) == ("failed", runspace.NOT_ENDED_REASON)
        assert any(e.get("message") == runspace.NOT_ENDED for e in env.events(key[1], "error"))
        assert await env.mgr.held(folder) is True
        try:
            r = await env.mgr.start_run("demo", "A-05", tid)
        except RunError as e:
            assert e.code == "RUN_NOT_ENDED"
        else:
            await env.until(lambda: env.run(r["id"])["status"] != "running")
            assert env.run(r["id"])["status"] == "failed"
        assert len(env.sdk.clients) == 1  # no second worker in that folder
        started[0].ends = True
        assert await env.mgr.held(folder) is False

    asyncio.run(go())


@pytest.mark.parametrize("agent, status, where", [
    ("A-02", "review", ""),  # the reviewer works in its own folder, and reads the task's
    ("A-05", "ready", ""),
    ("A-05", "ready", "reviewer's"),
])
def test_no_start_and_no_take_over_beside_a_session_that_did_not_end(env, tmp_path, agent, status, where):
    env.sdk.behavior = hang()

    async def go():
        tid = env.task()
        r = await env.mgr.start_run("demo", "A-05", tid)
        key = ("demo", r["id"])
        await env.until(lambda: key in env.mgr.live and env.mgr.live[key].handle)
        folder = env.mgr.live[key].spec.workdir
        await env.mgr.stop(*key, by_moshpit=True)
        await env.until(lambda: env.run(r["id"])["status"] != "running")
        env.conn.execute("UPDATE task SET status = ? WHERE id = ?", (status, tid))
        env.conn.commit()
        env.mgr.browsers = unended(tmp_path, review_key(folder) if where else folder).pool
        env.mgr.flow = flow = Takes()
        with pytest.raises(RunError) as refused:
            await env.mgr.start_run("demo", agent, tid)
        assert refused.value.code == "RUN_NOT_ENDED"
        assert flow.taken == [] and len(env.sdk.clients) == 1

    asyncio.run(go())


def test_the_server_stops_only_after_every_browser_session_ended(env, tmp_path):
    """Also a session whose run is over already: nothing else ends it."""
    closing, go_on = threading.Event(), threading.Event()
    world = unended(tmp_path, str(tmp_path / "wt"))
    env.mgr.browsers = world.pool

    def close():
        closing.set()
        go_on.wait(30)
        return True

    world.started[0].close = close

    async def go():
        ending = asyncio.create_task(env.mgr.stop_all())
        await env.until(closing.is_set)
        await env.settle()
        assert not ending.done()
        go_on.set()
        await ending

    asyncio.run(go())
