"""No run starts when the system cannot make the sandbox that agent commands need."""

import os
import subprocess
import sys

import pytest

from moshpit import sandbox
from moshpit.privacy import short_reason
from moshpit.sandbox import nested_available
from moshpit.workers.base import RunSpec
from moshpit.workers.claude import ClaudeAdapter, SandboxUnavailable
from tests.fakes import FakeSDK, init_msg, result_msg, tool_msg, tool_result_msg
from tests.test_runs import run


def spec_in(where) -> RunSpec:
    return RunSpec(run_id="r", agent_id="a", workdir=str(where), prompt="go", system_append="", model="haiku",
                   mode="build")


def a_bwrap(where, script: str) -> None:
    where.mkdir(exist_ok=True)
    (where / "bwrap").write_text(f"#!/bin/sh\n{script}\n")
    (where / "bwrap").chmod(0o755)


@pytest.mark.parametrize("script, can", [("exit 0", True), ("echo 'denied by policy' >&2; exit 1", False)])
def test_the_start_check_runs_a_sandbox_inside_a_sandbox(tmp_path, monkeypatch, script, can):
    a_bwrap(tmp_path / "bin", f'case "$*" in *"unshare --user "*) {script};; esac; exit 3')
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")

    usable, why = nested_available()

    assert usable is can
    assert ("denied by policy" in why) is not can


def test_no_run_starts_and_the_reason_is_plain(tmp_path, monkeypatch):
    monkeypatch.delenv("MOSHPIT_BASH_SANDBOX", raising=False)
    monkeypatch.setattr(sandbox, "nested_available", lambda: (False, "the system refused"))
    sdk = FakeSDK()

    with pytest.raises(SandboxUnavailable) as e:
        run(ClaudeAdapter(sdk).start(spec_in(tmp_path)))

    assert not sdk.clients
    assert "No run starts" in str(e.value) and "the system refused" in str(e.value)
    assert "MOSHPIT_BASH_SANDBOX" not in str(e.value) and "apparmor" not in str(e.value).lower()


def test_a_system_with_nothing_to_check_with_is_not_refused_by_this_check(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))  # no bwrap, no unshare: the missing tool has its own refusal

    assert nested_available() == (True, "")


def test_the_start_check_passes_for_root_where_the_cli_runs_as_root():
    """The CLI keeps one capability for root; without it the check would refuse every run of a root user."""
    as_root = ["bwrap", "--unshare-user", "--uid", "0", "--gid", "0", "--cap-add", "ALL", "--bind", "/", "/",
               "--dev-bind", "/dev", "/dev", "--proc", "/proc", "--"]
    code = "from moshpit.sandbox import nested_available; print(nested_available())"
    if os.geteuid() == 0:
        as_root = []  # already root: one more sandbox around the check is not the case under test

    r = subprocess.run([*as_root, sys.executable, "-c", code], capture_output=True, text=True, timeout=30)

    assert r.stdout.strip() == "(True, '')", r.stdout + r.stderr


REAL_NESTED = nested_available  # taken before the suite's fixture replaces it


@pytest.mark.parametrize("refused_case", ['*"unshare --user "*', "*"])  # the nested sandbox; any sandbox
def test_a_refused_run_says_first_what_to_do(tmp_path, monkeypatch, refused_case):
    """A run error is cut at 200 characters, so the action comes first."""
    a_bwrap(tmp_path / "bin", f'case "$*" in {refused_case}) echo "not permitted by this system" >&2; exit 1;; esac')
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")
    monkeypatch.delenv("MOSHPIT_BASH_SANDBOX", raising=False)
    monkeypatch.setattr(sandbox, "nested_available", REAL_NESTED)
    sdk = FakeSDK()

    with pytest.raises(SandboxUnavailable) as e:
        run(ClaudeAdapter(sdk).start(spec_in(tmp_path)))

    shown = short_reason(f"{type(e.value).__name__}: {e.value}")
    assert not sdk.clients
    assert "Allow bubblewrap" in shown and "README" in shown and "restart moshpit" in shown, shown
    assert "MOSHPIT_BASH_SANDBOX" not in str(e.value)


@pytest.mark.parametrize("wording", [
    "Sandbox is required but failed to initialize: x",
    "Sandbox is required (sandbox.failIfUnavailable) and stopped being available in this session: x",
])
@pytest.mark.parametrize("is_error", [True, False])
def test_only_the_clis_error_about_the_sandbox_stops_the_run(tmp_path, wording, is_error):
    async def behavior(client, text):
        yield init_msg()
        yield tool_msg("Bash", {"command": "true"})
        yield tool_result_msg(content=wording, is_error=is_error)
        yield result_msg()

    async def go():
        adapter = ClaudeAdapter(FakeSDK(behavior))
        handle = await adapter.start(spec_in(tmp_path))
        events = []
        async for event in adapter.events(handle):
            events.append(event)
            if event.kind in ("turn_end", "finished"):
                break
        await adapter.stop(handle)
        return events

    events = run(go())

    stopped = [e for e in events if e.kind == "error" and "sandbox did not start" in e.data["message"]]
    assert len(stopped) == (1 if is_error else 0), [(e.kind, e.data) for e in events]
