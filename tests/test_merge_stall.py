"""A merge request that fails is never silent: the task goes stuck with a path-free cause on its card, and the lead is
told once. A clash with main still goes back to the builder, and a request that only waits stays in review."""

import pytest

from moshpit.flow import checks
from moshpit.gates.errors import GateError
from tests.test_flow import manual  # noqa: F401  (fixture)
from tests.test_merge_check_and_later import _builder, _task_in_review

PID = "demo"
HOME_PATH = "/home/someone/secret-repo"


@pytest.fixture
def ready(manual):  # noqa: F811
    """A task in review with passing checks, and the flow that would ask for its merge."""
    _builder(manual)
    tid = _task_in_review(manual)
    return manual, manual.c.app.state.flow, tid


def _ask(f, flow, tid):
    f.c.portal.call(lambda: flow._auto_merge_request(PID, tid))


def _lead_notices(f, tid):
    return [t for role, t in f.script.calls if role == "lead" and tid in t and "is stuck" in t]


def _stuck_cause(f, tid):
    assert f.task(tid)["status"] == "stuck"
    card = f.get("/next").json()["action"]
    assert card["kind"] == "stuck" and tid in card["title"]
    return card["detail"]


def _merge_result(monkeypatch, result):
    monkeypatch.setattr(checks, "merged_with_main", lambda *a, **k: result)


def test_a_git_error_in_the_merge_check_sticks_the_task_with_a_clean_cause_and_one_lead_notice(ready, monkeypatch):
    f, flow, tid = ready
    _merge_result(monkeypatch, {"ok": False, "reason": "error", "log_tail": f"fatal: cannot lock {HOME_PATH}/.git"})
    _ask(f, flow, tid)
    cause = _stuck_cause(f, tid)
    assert "merge check" in cause and "retry the review" in cause
    assert HOME_PATH not in cause and "fatal" not in cause
    f.until(lambda: _lead_notices(f, tid), "the lead is told")
    assert len(_lead_notices(f, tid)) == 1 and HOME_PATH not in _lead_notices(f, tid)[0]


def test_an_exception_in_the_merge_check_sticks_the_task_without_the_raw_text(ready, monkeypatch):
    f, flow, tid = ready

    def boom(*a, **k):
        raise RuntimeError(f"cannot read {HOME_PATH}/x")

    monkeypatch.setattr(checks, "merged_with_main", boom)
    _ask(f, flow, tid)
    cause = _stuck_cause(f, tid)
    assert "RuntimeError" in cause and HOME_PATH not in cause and "cannot read" not in cause
    f.until(lambda: _lead_notices(f, tid), "the lead is told")


def test_a_gate_error_of_the_request_sticks_the_task(ready, monkeypatch):
    f, flow, tid = ready

    def refuse(c, pid, tid, **kw):
        raise GateError(409, "CHECKS_REQUIRED", f"task {tid}: the tests have not run on this commit")

    monkeypatch.setattr(flow, "request_merge", refuse)
    _ask(f, flow, tid)
    assert "the tests have not run on this commit" in _stuck_cause(f, tid)
    f.until(lambda: _lead_notices(f, tid), "the lead is told")


def test_a_known_fix_code_sticks_at_once_with_its_fix(ready, monkeypatch):
    f, flow, tid = ready

    def refuse(c, pid, tid, **kw):
        raise GateError(409, "NO_WORKTREE", "the worktree is gone")

    monkeypatch.setattr(flow, "request_merge", refuse)
    _ask(f, flow, tid)
    assert "Bring the worktree folder back, then retry the review" in _stuck_cause(f, tid)


def test_a_second_failure_does_not_tell_the_lead_twice(ready, monkeypatch):
    f, flow, tid = ready
    _merge_result(monkeypatch, {"ok": False, "reason": "error", "log_tail": "x"})
    _ask(f, flow, tid)
    f.until(lambda: _lead_notices(f, tid), "the lead is told")
    _ask(f, flow, tid)
    assert f.task(tid)["status"] == "stuck" and len(_lead_notices(f, tid)) == 1
    assert len(f.sql("SELECT 1 FROM audit_event WHERE action = 'merge request failed' AND object_id = ?", tid)) == 1


def test_a_clash_with_main_still_goes_back_to_the_builder(ready, monkeypatch):
    f, flow, tid = ready
    _merge_result(monkeypatch, {"ok": False, "reason": "conflict", "files": ["add.py"], "log_tail": "CONFLICT"})
    _ask(f, flow, tid)
    assert f.task(tid)["status"] == "building" and not _lead_notices(f, tid)


# the guard: every way a merge request can end in the auto path ------------------------------------------------

EXITS = [  # (what the request does, the status of the task after, a lead notice)
    ("NOT_IN_REVIEW", "review", False),  # it moved on by itself
    ("MERGE_CHECK_RUNNING", "review", False),  # another request is on it
    ("ACCEPTANCE_PENDING", "review", False),  # waits for the scenarios, asked again when they pass
    ("MERGE_CHECK", "building", False),  # a clash: the builder fixes it
    ("MERGE_HYGIENE", "building", False),
    ("MERGE_CHECK_ERROR", "stuck", True),
    ("CHECKS_REQUIRED", "stuck", True),
    ("REVIEW_CHANGES", "review", False),  # the review itself sends the task back
    ("REVIEW_REQUIRED", "review", False),  # the approval of this round asks again
    ("SOMETHING_NEW", "stuck", True),  # a code nobody listed is not silent either
    ("RAISES", "stuck", True),
]


@pytest.mark.parametrize("code,status,notice", EXITS)
def test_no_exit_of_the_merge_request_leaves_the_task_without_a_next_step(ready, monkeypatch, code, status, notice):
    f, flow, tid = ready

    def request(c, pid, tid, **kw):
        if code == "RAISES":
            raise OSError("disk gone")
        raise GateError(409, code, f"{code} text")

    monkeypatch.setattr(flow, "request_merge", request)
    _ask(f, flow, tid)
    assert f.task(tid)["status"] == status
    if notice:
        f.until(lambda: _lead_notices(f, tid), "the lead is told")
    else:
        assert not _lead_notices(f, tid)


# a task sent back too often ----------------------------------------------------------------------------------

def test_a_task_sent_back_too_often_sticks_with_its_cause_and_one_lead_notice(ready, monkeypatch):
    f, flow, tid = ready
    monkeypatch.setattr(checks, "failed_runs", lambda c, pid, tid: flow.max_test_failures)
    for _ in range(2):  # the second send back finds it stuck: no second notice
        f.c.portal.call(lambda: flow._send_back(PID, tid, "tests failed", stuck_note="rebase on main"))
    cause = _stuck_cause(f, tid)
    assert f"{flow.max_test_failures} failed test runs" in cause and "rebase on main" in cause
    f.until(lambda: _lead_notices(f, tid), "the lead is told")
    assert len(_lead_notices(f, tid)) == 1
