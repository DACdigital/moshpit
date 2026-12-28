"""moshpit never changes os.environ after it starts, and the agent CLI gets only an allow-listed env.

The SDK builds the child env as {**os.environ, **options.env}: it can add or override a name but never remove one.
So the CLI is started through a small wrapper (workers/cli_env.sh, inside the installed package) that runs
`/usr/bin/env -i` with the allow-listed names and execs the real CLI by absolute path. Every other name is ABSENT in
the CLI, not empty. os.environ itself is read and never written, so a coroutine or a thread that reads one of
moshpit's own settings while a child starts sees the same values as before.

The states of the process env: before a connect, during it (another coroutine and a thread are running), after it,
and after a connect that raised."""

import asyncio
import os
import stat
import subprocess
import threading
from pathlib import Path

import pytest

import moshpit
from moshpit import db
from moshpit.runs.manager import deny_read
from moshpit.workers import claude
from moshpit.workers.base import Seat
from moshpit.workers.claude import ClaudeAdapter, extra_path
from tests.test_claude_adapter import spec
from tests.waiting import WAIT_S, until_async

SECRETS = {"GITHUB_TOKEN": "FAKE-github-token", "GH_TOKEN": "FAKE-gh-token", "SSH_AUTH_SOCK": "/FAKE-sock",
           "AWS_SECRET_ACCESS_KEY": "FAKE-aws", "ANTHROPIC_API_KEY": "FAKE-anthropic", "MOSHPIT_FORGE_X": "FAKE-forge",
           "LD_PRELOAD": "/FAKE/lib.so", "BASH_ENV": "/FAKE/bashrc", "GIT_DIR": "/FAKE/git-dir"}
LISTED = {"PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TERM", "CLAUDE_CONFIG_DIR", "ENABLE_CLAUDEAI_MCP_SERVERS",
          "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_AGENT_SDK_VERSION", "CLAUDE_CODE_SDK_READS_SESSION_STATE", "PWD",
          "CLAUDE_AGENT_SDK_CLIENT_APP", "CLAUDE_AGENT_SDK_DERIVED_CLIENT_APP",
          "CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING", "CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR",
          "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0", "GIT_CONFIG_NOSYSTEM"}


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


async def in_flight(entered: asyncio.Event, task: asyncio.Task, timeout_s: float = WAIT_S):
    """Wait until the connect is in flight. A start that fails before it connects (a refused wrapper, say) ends the
    task first: its error is raised here at once, and a start that never gets there fails after timeout_s. A test
    never hangs on a gate that nobody opens."""
    waiter = asyncio.ensure_future(entered.wait())
    try:
        await asyncio.wait({waiter, task}, timeout=timeout_s, return_when=asyncio.FIRST_COMPLETED)
    finally:
        waiter.cancel()
    if task.done() and not entered.is_set():
        task.result()  # raises the start's own error
        raise AssertionError("the start ended without connecting")
    if not entered.is_set():
        task.cancel()
        raise AssertionError("the connect was not reached")


@pytest.fixture
def settings(monkeypatch, tmp_path):
    for k, v in SECRETS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("MOSHPIT_DENY_READ", str(tmp_path / "fake-deny"))
    monkeypatch.setenv("MOSHPIT_EXTRA_PATH", "/fake/extra/bin")
    monkeypatch.setenv("MOSHPIT_DB", str(tmp_path / "db" / "fake.db"))
    return tmp_path


def project_row(conn, tmp_path):
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', ?, 't')",
                 (str(tmp_path / "repo"),))
    conn.commit()
    return dict(conn.execute("SELECT * FROM project WHERE id = 'p'").fetchone())


def settings_seen(conn, project, tmp_path):
    return {"deny": str((tmp_path / "fake-deny").resolve()) in deny_read(conn, project, tmp_path / "data"),
            "extra": extra_path()}


EXPECTED = {"deny": True, "extra": "/fake/extra/bin"}


async def look_during(conn, project, tmp_path, before):
    """Everything another coroutine and a thread can see while a connect is in flight."""
    assert dict(os.environ) == before
    here = settings_seen(conn, project, tmp_path)
    box = {}

    def in_thread():
        box["env"] = dict(os.environ)
        box["extra"], box["db"] = extra_path(), str(db.default_db_path())

    t = threading.Thread(target=in_thread)
    t.start()
    await asyncio.to_thread(t.join)
    assert box["env"] == before
    assert box["extra"] == "/fake/extra/bin" and box["db"].endswith("fake.db")
    return here


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    """A CLI that writes the environment it was started with (NUL separated) to a file and exits. The dump goes to a
    part file and is moved into place last, so `seen.dump_path` exists only when the whole dump is written."""
    dump = tmp_path / "cli-env.dump"
    cli = tmp_path / "fake-claude"
    cli.write_text(f'#!/bin/sh\n[ "$1" = --version ] && echo 9.9.9 && exit 0\n'
                   f'/usr/bin/env -0 > {dump}.part && mv {dump}.part {dump}\n')
    cli.chmod(0o755)
    monkeypatch.setattr(claude, "resolve_cli", lambda: str(cli), raising=False)

    def seen() -> dict[str, str]:
        raw = dump.read_bytes().decode()
        return dict(item.split("=", 1) for item in raw.split("\0") if item)
    seen.dump_path = dump
    return seen


def start_the_cli_like_the_sdk(opts):
    """What the SDK does in connect(): the command is cli_path and the flags, the env is os.environ with options.env
    on top (it drops CLAUDECODE itself)."""
    merged = {**{k: v for k, v in os.environ.items() if k != "CLAUDECODE"}, **opts.env}
    return subprocess.run([str(opts.cli_path), "--print", "--flag"], env=merged, capture_output=True, text=True,
                          check=True)


def options(tmp_path, **kw):
    adapter = ClaudeAdapter(lambda o: None)
    sess = claude._Session(spec(tmp_path, prompt="", **kw), "s-1")
    return adapter.build_options(sess)


# From inside the child -------------------------------------------------------------------------------------------

def test_every_name_that_is_not_listed_is_absent_in_the_cli(settings, fake_cli):
    start_the_cli_like_the_sdk(options(settings))
    child = fake_cli()
    for name in SECRETS:
        assert name not in child, name  # absent, not empty
    assert set(child) <= LISTED, sorted(set(child) - LISTED)
    assert not any(v in "\n".join(child.values()) for v in SECRETS.values())
    assert "MOSHPIT_DENY_READ" not in child and "MOSHPIT_DB" not in child
    assert "MOSHPIT_CHILD_KEEP" not in child and "MOSHPIT_CHILD_CLI" not in child  # the wrapper's own input is gone too


def test_the_listed_names_have_their_clean_values(settings, fake_cli, monkeypatch):
    monkeypatch.setenv("HOME", "/FAKE/home")
    monkeypatch.setenv("PATH", "/FAKE/bin:/usr/bin")
    start_the_cli_like_the_sdk(options(settings))
    child = fake_cli()
    assert child["HOME"] == "/FAKE/home"
    assert child["PATH"] == "/fake/extra/bin:/FAKE/bin:/usr/bin"  # MOSHPIT_EXTRA_PATH goes in front
    assert child["CLAUDE_CONFIG_DIR"] == "/seat/dir" and child["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"


def test_a_name_the_run_asks_for_is_passed_and_nothing_else(settings, fake_cli):
    start_the_cli_like_the_sdk(options(settings, env={"ANTHROPIC_BASE_URL": "http://fake:1"}))
    child = fake_cli()
    assert child["ANTHROPIC_BASE_URL"] == "http://fake:1"
    assert "GH_TOKEN" not in child


def test_a_value_with_spaces_and_a_quote_arrives_whole(settings, fake_cli, monkeypatch):
    monkeypatch.setenv("HOME", "/FAKE/my home/it's")
    start_the_cli_like_the_sdk(options(settings))
    assert fake_cli()["HOME"] == "/FAKE/my home/it's"


def test_the_cli_gets_its_flags(settings, tmp_path, monkeypatch):
    cli = tmp_path / "args-claude"
    out = tmp_path / "args.txt"
    cli.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {out}\n')
    cli.chmod(0o755)
    monkeypatch.setattr(claude, "resolve_cli", lambda: str(cli), raising=False)
    start_the_cli_like_the_sdk(options(settings))
    assert out.read_text().split() == ["--print", "--flag"]


def test_the_usage_probe_starts_the_cli_the_same_way(settings, fake_cli):
    seen = []

    class Capture(SlowClient):
        def __init__(self, opts):
            super().__init__(opts, asyncio.Event(), asyncio.Event())
            self.gate.set()
            seen.append(opts)

    asyncio.run(ClaudeAdapter(Capture).usage(Seat("u", "/seat")))
    start_the_cli_like_the_sdk(seen[0])
    child = fake_cli()
    assert not set(SECRETS) & set(child) and set(child) <= LISTED


def test_the_real_sdk_transport_starts_the_wrapper(settings, fake_cli):
    """connect() of the SDK itself, with the fake CLI: the dump is written, so cli_path and env were used."""
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    opts = options(settings)

    async def go():
        t = SubprocessCLITransport(prompt="x", options=opts)
        await t.connect()
        await until_async(lambda: fake_cli.dump_path.exists(), what="the cli wrote its env dump")
        with __import__("contextlib").suppress(Exception):
            await t.close()

    asyncio.run(go())
    child = fake_cli()
    assert not set(SECRETS) & set(child) and set(child) <= LISTED, sorted(child)


# The wrapper itself ----------------------------------------------------------------------------------------------

def test_the_wrapper_comes_from_the_installed_package_and_runs_from_a_private_copy(settings):
    package = Path(moshpit.__file__).resolve().parent
    assert claude.WRAPPER.resolve().parent == package / "workers"
    claude.stage_wrapper(settings / "data")
    staged = Path(claude.cli_wrapper())
    assert settings / "data" in staged.parents and staged.name == "cli_env.sh"
    assert stat.S_IMODE(staged.lstat().st_mode) == 0o500 and staged.lstat().st_uid == os.getuid()


def test_a_group_writable_packaged_wrapper_still_starts_the_cli(settings, fake_cli, tmp_path, monkeypatch):
    """The checkout mode (0775 under umask 002) must not stop an agent from starting."""
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    src = pkg / "cli_env.sh"
    src.write_bytes(claude.WRAPPER.read_bytes())
    src.chmod(0o775)
    monkeypatch.setattr(claude, "PACKAGE_DIR", pkg, raising=False)
    monkeypatch.setattr(claude, "WRAPPER", src)
    claude.stage_wrapper(settings / "data")
    start_the_cli_like_the_sdk(options(settings))
    assert "PATH" in fake_cli()


def test_a_start_that_fails_before_it_connects_fails_fast(settings, monkeypatch):
    monkeypatch.setattr(claude, "cli_wrapper", lambda: (_ for _ in ()).throw(RuntimeError("refused")))

    async def go():
        gate, entered = asyncio.Event(), asyncio.Event()
        task = asyncio.create_task(ClaudeAdapter(lambda o: SlowClient(o, gate, entered)).start(spec(settings, prompt="")))
        await in_flight(entered, task)

    with pytest.raises(RuntimeError, match="refused"):
        asyncio.run(asyncio.wait_for(go(), WAIT_S))  # the usual wait (tests/waiting.py)


@pytest.mark.parametrize("name", ["cli", "keep", "name", "value", "count"])
def test_a_name_that_equals_one_of_the_wrappers_own_variables_arrives_whole(settings, fake_cli, name):
    """The wrapper's own shell variables are prefixed (_mp_...), so a passed-on name can never collide with them."""
    cli_path, env = claude.cli_launch({"PATH": "/usr/bin", name: f"FAKE-{name}-value"})
    merged = {**{k: v for k, v in os.environ.items()}, **env}
    subprocess.run([cli_path, "--print"], env=merged, capture_output=True, check=True)
    assert fake_cli()[name] == f"FAKE-{name}-value"


def test_the_real_cli_must_be_an_absolute_path(settings, tmp_path, monkeypatch):
    monkeypatch.setattr(claude, "resolve_cli", lambda: "claude", raising=False)
    with pytest.raises(RuntimeError, match="absolute"):
        options(settings)


# os.environ is never written -------------------------------------------------------------------------------------

@pytest.mark.parametrize("how", ["start", "usage"])
@pytest.mark.parametrize("fail", [False, True])
def test_os_environ_is_the_same_before_during_and_after_a_connect(settings, conn, fake_cli, how, fail):
    project = project_row(conn, settings)
    before = dict(os.environ)
    assert settings_seen(conn, project, settings) == EXPECTED

    async def go():
        gate, entered = asyncio.Event(), asyncio.Event()

        def factory(opts):
            return SlowClient(opts, gate, entered, fail)

        adapter = ClaudeAdapter(factory)
        coro = adapter.start(spec(settings, prompt="")) if how == "start" else adapter.usage(Seat("u", "/seat"))
        task = asyncio.create_task(coro)
        await in_flight(entered, task)
        during = await look_during(conn, project, settings, before)
        gate.set()
        try:
            await task
        except RuntimeError:
            assert fail and how == "start"
        return during

    assert asyncio.run(go()) == EXPECTED
    assert dict(os.environ) == before  # after, and after an exception inside the connect
    assert list(os.environ) == list(before)


def test_a_concurrent_run_keeps_the_deny_list_during_another_runs_connect(settings, conn, fake_cli):
    project = project_row(conn, settings)
    before = dict(os.environ)

    async def go():
        gate, entered = asyncio.Event(), asyncio.Event()
        adapter = ClaudeAdapter(lambda o: SlowClient(o, gate, entered))
        first = asyncio.create_task(adapter.start(spec(settings, prompt="", run_id="A-01.1")))
        await in_flight(entered, first)
        seen = settings_seen(conn, project, settings)  # what the second run's start would read
        second = asyncio.create_task(adapter.start(spec(settings, prompt="", run_id="A-02.1")))
        await asyncio.sleep(0)
        gate.set()
        await asyncio.gather(first, second)
        return seen

    assert asyncio.run(go()) == EXPECTED
    assert dict(os.environ) == before


def test_the_scrub_helper_is_gone():
    assert not hasattr(claude, "scrubbed_process_env")
