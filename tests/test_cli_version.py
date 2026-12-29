"""No run starts on a claude CLI that is too old to keep text in a prompt as text. The CLI here is a fake script that
prints a version, started through moshpit's own wrapper."""

import asyncio
import os
import signal
from pathlib import Path

import claude_agent_sdk
import pytest
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

from moshpit.privacy import short_reason
from moshpit.workers import claude
from moshpit.workers.base import RunSpec, SessionRef
from moshpit.workers.claude import ClaudeAdapter
from tests.fakes import FakeSDK
from tests.run_env import Env
from tests.test_runs import run
from tests.waiting import WAIT_S, until

BUNDLED_CLI = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
RESOLVE_CLI = claude.resolve_cli  # taken at import: tests/conftest.py replaces it for every test


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    yield e
    e.close()


@pytest.fixture
def cli(tmp_path, monkeypatch):
    """Make `script` (the body of a shell script) the CLI that moshpit finds."""

    def install(script: str) -> str:
        path = tmp_path / "fake-claude"
        path.write_text(f"#!/bin/sh\n{script}\n")
        path.chmod(0o755)
        monkeypatch.setattr(claude, "resolve_cli", lambda: str(path))  # as tests/conftest.py does
        return str(path)
    return install


def printing(text: str) -> str:
    return f"printf '%s\\n' '{text}'"


def start(tmp_path, adapter: ClaudeAdapter, resume: bool = False, env: dict[str, str] | None = None) -> None:
    spec = RunSpec(run_id="r", agent_id="a", workdir=str(tmp_path), prompt="", system_append="", model="haiku",
                   mode="build", env=env or {})

    async def go():
        handle = await (adapter.resume(SessionRef("s-1", spec.workdir), spec) if resume else adapter.start(spec))
        await adapter.stop(handle)
    asyncio.run(go())


@pytest.mark.parametrize("version", ["2.1.299", "2.1.337", "2.2.0", "3.0.0", "10.0.0"])
def test_a_new_enough_cli_starts(tmp_path, cli, version):
    cli(printing(f"{version} (Claude Code)"))
    sdk = FakeSDK()
    start(tmp_path, ClaudeAdapter(sdk))
    assert len(sdk.clients) == 1


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("version", ["2.1.298", "2.0.999", "1.9.999", "0.0.1"])
def test_an_old_cli_is_refused_and_the_message_says_what_to_do(tmp_path, cli, version, resume):
    asked = tmp_path / "asked"
    cli(f"echo >> '{asked}'; {printing(f'{version} (Claude Code)')}")
    sdk = FakeSDK()
    with pytest.raises(RuntimeError) as refused:
        start(tmp_path, ClaudeAdapter(sdk), resume)
    assert not sdk.clients
    assert asked.read_text() == "\n", "the same file, found again, is not asked twice"
    said = short_reason(f"{type(refused.value).__name__}: {refused.value}")  # as a run records it
    assert str(refused.value) in said, "cut or scrubbed"
    assert "2.1.299 or later" in said and version in said and "`uv sync`" in said and "`claude update`" in said


@pytest.mark.parametrize("script", [
    "true",
    printing("Claude Code"),
    printing("v2.1.337"),
    printing("2.1 (Claude Code)"),
    printing("2.1.337-next (Claude Code)"),
    printing("9" * 5000 + ".0.0"),
    "printf '\\377\\n'",
    f"printf '%0100000d' 0; {printing('2.1.337')}",  # a first line without an end
    printing("2.1.337 (Claude Code)") + "; exit 1",
    "exec /FAKE/not/there",
    f"{printing('2.1.337')}; head -c 300000 /dev/zero",  # a good version, then far more than a version
], ids=["silent", "no number", "prefix", "two parts", "suffix", "huge number", "not text", "endless line", "failed",
        "cannot run", "writes too much"])
def test_a_cli_whose_version_cannot_be_read_is_refused(tmp_path, cli, script):
    cli(script)
    sdk = FakeSDK()
    with pytest.raises(RuntimeError, match=r"2\.1\.299 or later.*cannot be read"):
        start(tmp_path, ClaudeAdapter(sdk))
    assert not sdk.clients


def test_a_cli_that_cannot_be_started_gives_no_version(tmp_path):
    missing = str(tmp_path / "none")  # as when the wrapper is gone: the start itself fails
    assert asyncio.run(claude.cli_version_line(missing, {"MOSHPIT_CHILD_CLI": missing}, 5)) == b""


def ended(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):  # gone before the open, or between the open and the read
        return True
    return state == "Z"


GOOD = printing("2.1.337")
# A child that sleeps must outlast the waits below, or it ends by itself and the test cannot fail.
OUTLASTS = int(WAIT_S) * 2


def test_a_child_the_cli_leaves_behind_is_ended_and_holds_nothing_up(tmp_path, cli):
    child = tmp_path / "child.pid"
    cli(f"sleep {OUTLASTS} & echo $! > '{child}'; {GOOD}")  # the child holds stdout, the CLI itself has answered
    sdk = FakeSDK()
    start(tmp_path, ClaudeAdapter(sdk))
    assert sdk.clients
    pid = int(child.read_text())
    until(lambda: ended(pid), "the child of the CLI is ended")


# Each script may start one child and writes its pid to "$PID". `ends`: the child is in the group of the CLI.
@pytest.mark.parametrize("script, ends", [
    # A good version comes, but too late. The child is away from stdout: only ending the whole group ends it.
    (f'sleep {OUTLASTS} >/dev/null 2>&1 & echo $! > "$PID"; wait; {GOOD}', True),
    (f'echo $$ > "$PID"; {GOOD}; exec yes', True),  # it writes on for ever
    (f'echo $$ > "$PID"; {GOOD}; head -c 300000 /dev/zero; sleep {OUTLASTS}', True),  # more than anyone reads
    (f'setsid sleep {OUTLASTS} & echo $! > "$PID"; wait; {GOOD}', False),  # a child out of reach that holds stdout
], ids=["silent", "writes on", "writes much", "child in its own session"])
def test_a_cli_that_does_not_finish_is_refused_in_time_and_ended(tmp_path, cli, script, ends):
    child = tmp_path / "child.pid"
    cli(f"PID='{child}'; {script}")
    adapter = ClaudeAdapter(FakeSDK())
    adapter.version_timeout_s = 5  # room for a loaded machine to start the script before the limit
    try:
        with pytest.raises(RuntimeError, match="cannot be read"):
            start(tmp_path, adapter)
        pid = int(child.read_text())  # no file: the script never got as far as this, and nothing was tested
        if ends:
            until(lambda: ended(pid), "the CLI and its child are ended")
        else:
            assert not ended(pid), "the start waited for a child it cannot end"
    finally:
        if not ends and child.exists() and not ended(int(child.read_text())):
            os.kill(int(child.read_text()), signal.SIGKILL)  # this test's own child


@pytest.mark.parametrize("to, removed, expected", [
    ("2.1.337", False, None),
    ("2.1.337", True, None),  # the old version file is gone as well
    ("2.1.200", False, "would start 2.1.200"),  # updated, and still too old: the message is about the new one
])
def test_an_update_of_the_cli_is_seen_without_a_restart(tmp_path, monkeypatch, to, removed, expected):
    """The usual layout of an own CLI: the name is a link to one file per version."""
    link = tmp_path / "claude"

    def version(number: str) -> Path:
        path = tmp_path / "v" / number
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"#!/bin/sh\n{printing(number)}\n")
        path.chmod(0o755)
        return path

    old = version("2.1.100")
    link.symlink_to(old)
    # The real lookup and its cache; only the SDK's search (which would find its bundled CLI) is replaced.
    monkeypatch.setattr(claude, "resolve_cli", RESOLVE_CLI)
    monkeypatch.setattr(claude, "_cli_path", None)
    monkeypatch.setattr(SubprocessCLITransport, "_find_cli", lambda self: str(link))
    sdk = FakeSDK()
    adapter = ClaudeAdapter(sdk)
    with pytest.raises(RuntimeError, match="would start 2.1.100"):
        start(tmp_path, adapter)
    link.unlink()
    link.symlink_to(version(to))
    if removed:
        old.unlink()
    if expected:
        with pytest.raises(RuntimeError, match=expected):
            start(tmp_path, adapter)
        assert not sdk.clients
    else:
        start(tmp_path, adapter)
        started = sdk.clients[0].options.env["MOSHPIT_CHILD_CLI"]
        assert started == str((tmp_path / "v" / to).resolve()), "the start uses the CLI that was checked"


def test_the_version_is_read_again_at_every_start(tmp_path, cli):
    adapter = ClaudeAdapter(FakeSDK())
    cli(printing("2.1.337 (Claude Code)"))
    start(tmp_path, adapter)
    cli(printing("2.1.100 (Claude Code)"))  # the same path: replaced while moshpit runs
    with pytest.raises(RuntimeError, match="2.1.100"):
        start(tmp_path, adapter)


def test_the_bundled_cli_is_new_enough(tmp_path, monkeypatch):
    monkeypatch.setattr(claude, "resolve_cli", lambda: str(BUNDLED_CLI))
    sdk = FakeSDK()
    start(tmp_path, ClaudeAdapter(sdk))
    assert sdk.clients


def test_a_run_on_an_old_cli_fails_and_says_why(env, cli):
    cli(printing("2.1.100 (Claude Code)"))
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run("A-05.1")["status"] != "running")

    run(go())
    assert env.run("A-05.1")["status"] == "failed" and not env.sdk.clients
    said = " ".join(e["message"] for e in env.events("A-05.1", "error"))
    assert "2.1.299 or later" in said and "2.1.100" in said and "`claude update`" in said
