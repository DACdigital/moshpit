"""No run starts when the system cannot make the sandbox that agent commands need."""

import os
import subprocess
import sys

import pytest

from moshpit import sandbox
from moshpit.sandbox import nested_available
from moshpit.workers.base import RunSpec
from moshpit.workers.claude import ClaudeAdapter, SandboxUnavailable
from tests.fakes import FakeSDK
from tests.test_runs import run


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
    spec = RunSpec(run_id="r", agent_id="a", workdir=str(tmp_path), prompt="go", system_append="", model="haiku",
                   mode="build")

    with pytest.raises(SandboxUnavailable) as e:
        run(ClaudeAdapter(sdk).start(spec))

    assert not sdk.clients
    assert "No run starts without it" in str(e.value) and "the system refused" in str(e.value)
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
