"""The merge request of a task that waits for a command: only an auto merge asks again, and a task whose checks
already run is not sent through them a second time."""

import json
import subprocess

import pytest

from moshpit import sandbox
from moshpit.flow import mobilecheck
from tests.test_merge_commands import ACCEPTED, f, operator_accepts, ready_to_merge  # noqa: F401

SLOW = "sleep 5"  # a test command whose run is still going when the next ask arrives


@pytest.fixture
def runs(monkeypatch):
    """(kind, command) of everything that reaches the runner. Setup is only recorded; the rest runs for real, without
    the sandbox: the test host has no bubblewrap, so the real runner would refuse every command."""
    calls: list[tuple[str, str]] = []

    def run(cmd, *, kind, cwd, timeout, **kw):
        calls.append((kind, " ".join(cmd) if isinstance(cmd, list) else cmd))
        if kind == "setup":
            return sandbox.RunResult(0, "")
        r = subprocess.run(list(cmd), cwd=str(cwd), timeout=timeout, capture_output=True, text=True)
        return sandbox.RunResult(r.returncode, r.stdout, r.stderr)

    def beside(app, check, launcher, *, kind, input_data, **kw):
        calls.append((kind, " ".join(app)))
        nonce = json.loads(input_data)["nonce"]
        return sandbox.RunResult(0, json.dumps({"status": "pass", "message": "", "findings": [], "nonce": nonce}))

    monkeypatch.setattr(sandbox, "run_project_command", run)
    monkeypatch.setattr(sandbox, "run_beside", beside)
    monkeypatch.setattr(sandbox, "network_refusal", lambda: None)
    monkeypatch.setattr(mobilecheck, "find_chrome", lambda: "/bin/true")
    return calls


def waiting_task(f):
    """The builder's task, in review, whose merge request waits for an acceptance command: the accepted test command is
    not pytest, no acceptance command is accepted, and the wait is recorded in the audit."""
    operator_accepts(f, {"test": ACCEPTED["test"]})
    tid = ready_to_merge(f)
    service = f.c.app.state.flow
    service.auto_merge_request = True
    with service.conn() as c:
        service.release_waiting_builders(c, "demo", "R-1")
    f.until(lambda: f.sql("SELECT 1 FROM audit_event WHERE project_id = 'demo' AND object_type = 'task'"
                          " AND object_id = ? AND action = 'auto merge request failed'"
                          " AND detail LIKE ?", tid, "%NO_ACCEPTANCE%"), "the wait to be recorded")
    return tid, service


@pytest.mark.parametrize("auto", [False, True], ids=["switch off", "switch on"])
def test_a_command_release_asks_only_when_auto_merge_is_on(f, runs, auto):
    tid, service = waiting_task(f)
    service.auto_merge_request = auto
    assert service.release_command_waiting("demo") == ([tid] if auto else [])


def test_a_task_whose_checks_are_running_is_not_checked_again(f, runs):
    tid, service = waiting_task(f)
    operator_accepts(f, {"test": SLOW})  # the results on hand are from another command: the checks must run again
    assert service.release_command_waiting("demo") == [tid]  # the task asks again
    f.until(lambda: any(k == "test" and "sleep" in line for k, line in runs), "the slow checks to start")
    assert service.release_command_waiting("demo") == [tid]  # a second ask while the checks still run
    f.until(lambda: f.sql("SELECT 1 FROM test_result WHERE project_id = 'demo' AND task_id = ?"
                          " AND command = ?", tid, SLOW), "the slow checks to finish")
    assert len([1 for k, line in runs if k == "test" and "sleep" in line]) == 1
