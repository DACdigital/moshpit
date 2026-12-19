"""moshpit never changes os.environ after it starts, not even while a child is being started.

The SDK merges os.environ into the child env and options.env can add or override a name but not remove one, so the
child env is an explicit dict in which every inherited name that is not on the allow list is set to an empty string.
The states of the process env are: before a connect, during it (another coroutine and a thread are running), after
it, and after a connect that raised. In every one of them os.environ is the same and moshpit's own settings read the
same values."""

import asyncio
import os
import threading

import pytest

from moshpit import db
from moshpit.runs.manager import deny_read
from moshpit.workers import claude
from moshpit.workers.base import Seat
from moshpit.workers.claude import ClaudeAdapter, extra_path, sandbox_enabled
from tests.fakes import FakeSDK
from tests.test_claude_adapter import spec

SECRETS = {"GITHUB_TOKEN": "FAKE-github-token", "GH_TOKEN": "FAKE-gh-token", "SSH_AUTH_SOCK": "/FAKE-sock",
           "AWS_SECRET_ACCESS_KEY": "FAKE-aws", "ANTHROPIC_API_KEY": "FAKE-anthropic", "MOSHPIT_FORGE_X": "FAKE-forge"}


class SlowClient:
    """A client whose connect waits for the test, so the test can look around while a connect is in flight."""

    def __init__(self, opts, gate: asyncio.Event, entered: asyncio.Event, fail: bool = False):
        self.options = opts
        self.gate, self.entered, self.fail = gate, entered, fail

    async def connect(self):
        self.entered.set()
        await self.gate.wait()
        if self.fail:
            raise RuntimeError("connect failed")

    async def disconnect(self):
        pass

    async def get_usage(self):
        return {}


@pytest.fixture
def settings(monkeypatch, tmp_path):
    for k, v in SECRETS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("MOSHPIT_DENY_READ", str(tmp_path / "fake-deny"))
    monkeypatch.setenv("MOSHPIT_EXTRA_PATH", "/fake/extra/bin")
    monkeypatch.setenv("MOSHPIT_BASH_SANDBOX", "0")
    monkeypatch.setenv("MOSHPIT_DB", str(tmp_path / "fake.db"))
    return tmp_path


def project_row(conn, tmp_path):
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', ?, 't')",
                 (str(tmp_path / "repo"),))
    conn.commit()
    return dict(conn.execute("SELECT * FROM project WHERE id = 'p'").fetchone())


def settings_seen(conn, project, tmp_path):
    return {"deny": str((tmp_path / "fake-deny").resolve()) in deny_read(conn, project, tmp_path / "data"),
            "extra": extra_path(), "sandbox": sandbox_enabled(), "db": str(db.default_db_path())}


EXPECTED = {"deny": True, "extra": "/fake/extra/bin", "sandbox": False}


async def look_during(conn, project, tmp_path, before):
    """Everything another coroutine and a thread can see while a connect is in flight."""
    assert dict(os.environ) == before
    here = settings_seen(conn, project, tmp_path)
    box = {}

    def in_thread():
        box["env"] = dict(os.environ)
        box["extra"], box["sandbox"], box["db"] = extra_path(), sandbox_enabled(), str(db.default_db_path())

    t = threading.Thread(target=in_thread)
    t.start()
    await asyncio.to_thread(t.join)
    assert box["env"] == before
    assert (box["extra"], box["sandbox"]) == ("/fake/extra/bin", False) and box["db"].endswith("fake.db")
    return here


@pytest.mark.parametrize("how", ["start", "usage"])
@pytest.mark.parametrize("fail", [False, True])
def test_os_environ_is_the_same_before_during_and_after_a_connect(settings, conn, how, fail):
    project = project_row(conn, settings)
    before = dict(os.environ)
    assert {k: v for k, v in settings_seen(conn, project, settings).items() if k != "db"} == EXPECTED

    async def go():
        gate, entered = asyncio.Event(), asyncio.Event()
        clients = []

        def factory(opts):
            clients.append(SlowClient(opts, gate, entered, fail))
            return clients[-1]

        adapter = ClaudeAdapter(factory)
        coro = adapter.start(spec(settings, prompt="")) if how == "start" else adapter.usage(Seat("u", "/seat"))
        task = asyncio.create_task(coro)
        await entered.wait()
        during = await look_during(conn, project, settings, before)
        gate.set()
        try:
            await task
        except RuntimeError:
            assert fail and how == "start"
        return during

    during = asyncio.run(go())
    assert {k: v for k, v in during.items() if k != "db"} == EXPECTED
    assert dict(os.environ) == before  # after, and after an exception inside the connect
    assert list(os.environ) == list(before)


def merged_like_the_sdk(opts_env):
    """What the SDK's child gets: os.environ, then options.env on top."""
    inherited = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}  # the SDK drops this one itself
    return {**inherited, **opts_env}


@pytest.mark.parametrize("how", ["run", "usage"])
def test_the_child_env_holds_no_inherited_secret(settings, how):
    seen = []

    class Capture(SlowClient):
        def __init__(self, opts):
            super().__init__(opts, asyncio.Event(), asyncio.Event())
            self.gate.set()
            seen.append(merged_like_the_sdk(opts.env))

    adapter = ClaudeAdapter(Capture)

    async def go():
        if how == "run":
            await adapter.start(spec(settings, prompt=""))
        else:
            await adapter.usage(Seat("u", "/seat"))

    asyncio.run(go())
    (child,) = seen
    names = {k for k, v in child.items() if v != ""}
    assert names <= {"PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TERM", "CLAUDE_CONFIG_DIR",
                     "ENABLE_CLAUDEAI_MCP_SERVERS"}, sorted(names)
    assert child["CLAUDE_CONFIG_DIR"] in ("/seat/dir", "/seat")
    assert child["PATH"].startswith("/fake/extra/bin:")
    text = "\n".join(child.values())
    assert not any(v in text for v in SECRETS.values())
    assert "FAKE-deny" not in text and "fake.db" not in text  # moshpit's own settings stay out of the child too


def test_a_name_the_run_asks_for_wins_over_the_blank(settings):
    seen = []

    class Capture(SlowClient):
        def __init__(self, opts):
            super().__init__(opts, asyncio.Event(), asyncio.Event())
            self.gate.set()
            seen.append(opts.env)

    asyncio.run(ClaudeAdapter(Capture).start(spec(settings, prompt="", env={"ANTHROPIC_BASE_URL": "http://fake:1"})))
    assert seen[0]["ANTHROPIC_BASE_URL"] == "http://fake:1" and seen[0]["GH_TOKEN"] == ""


def test_the_scrub_helper_is_gone():
    assert not hasattr(claude, "scrubbed_process_env")
    assert FakeSDK  # the shared fake is still importable from here
