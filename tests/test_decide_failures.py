"""A decision whose exception entry or cover entry fails to save: the gate stays decided, the reply is short and says
which part is missing, and nothing is left half done (git status clean, no open transaction, one audit row).

The failing step is real: a pre-commit hook that refuses the commit, or a SQL trigger that aborts the statement.
"""

import pytest

from tests.decide_failures import (audit_of_decision_fails, check_left_clean, committed, counter_update_fails,
                                   db_commit_fails, recorded_rows, refuse_commit_of)
from tests.test_control_mcp import Mcp
from tests.test_exception_decisions import env, raise_gate  # noqa: F401 (env is a fixture)
from tests.raised_gates import open_gate

pytestmark = pytest.mark.usefixtures("repo_hooks_run")

DECISIONS = ".moshpit/decisions.md"
OUTSIDE = {"branch": "feat/widget", "outside_owns": ["src/shared/util.py"]}
RISKY = {"gate": "risky", "title": "Allow npm install", "role": "frontend-dev", "action": "Bash(npm install left-pad)"}
NOT_SAVED = "approved, but the exception decision was not saved: "
COVER = "risky Bash(npm install*)"


def _decide_exception(f):
    a = raise_gate(f, "merge", "Merge feat/widget: list widgets", OUTSIDE)
    return a, f.ok(f.decide(a["id"], note="The helper change is small."))


def _bytes(f):
    return (f.repo / DECISIONS).read_bytes()


# Step 9: the exception-decision path. It runs when the gate is decided, not at a phase sign.

def test_step9_exception_decision_commit_fails(env):
    f = env
    before = _bytes(f)
    refuse_commit_of(f.repo, DECISIONS)
    a, done = _decide_exception(f)
    assert done["status"] == "approved" and "exception_decision" not in done["effects"]
    assert done["effects"]["exception_decision_error"].startswith(NOT_SAVED + "git commit failed")
    assert _bytes(f) == before and committed(f, DECISIONS) == before
    check_left_clean(f, done, step="exception decision")
    assert recorded_rows(f) == []
    assert f.sql("SELECT value FROM counter WHERE name = 'decision'") in ([], [{"value": 0}])
    assert f.decide(a["id"]).status_code == 409


def test_step9_exception_decision_counter_update_fails(env):
    f = env
    before = _bytes(f)
    counter_update_fails(f)  # the seeded entries are above the counter, so po.add moves it with an UPDATE
    a, done = _decide_exception(f)
    assert done["effects"]["exception_decision_error"].startswith(NOT_SAVED)
    assert _bytes(f) == before
    check_left_clean(f, done, step="exception decision")
    assert recorded_rows(f) == []


@pytest.mark.parametrize("fail", [audit_of_decision_fails, db_commit_fails], ids=["audit-row", "db-commit"])
def test_step9_a_committed_exception_entry_is_not_restored_when_the_audit_row_or_db_commit_fails(env, fail):
    f = env
    fail(f)
    a, done = _decide_exception(f)
    err = done["effects"]["exception_decision_error"]
    assert "decisions file" in err and "database" in err
    on_disk = _bytes(f)
    assert b"Exception (scope)" in on_disk and committed(f, DECISIONS) == on_disk
    assert "Record decision D-3" in f.git("log", "--format=%s")
    check_left_clean(f, done, step="exception decision")
    assert recorded_rows(f) == []


# The outer catches: the cover entry saved over HTTP and over MCP.

def test_http_cover_entry_failure_is_cleaned_and_the_reply_has_no_path(env):
    f = env
    before = _bytes(f)
    refuse_commit_of(f.repo, DECISIONS)
    a = open_gate(f.c.app, **RISKY)
    done = f.ok(f.decide(a["id"], note="dev deps are fine", covers=COVER))
    assert done["status"] == "approved" and "decision" not in done["effects"]
    assert done["effects"]["decision_error"].startswith("approved, but the decision was not saved: git commit failed")
    assert _bytes(f) == before
    check_left_clean(f, done, step="cover")
    assert recorded_rows(f) == []


def test_http_cover_entry_with_a_failing_audit_row_keeps_the_committed_file(env):
    f = env
    audit_of_decision_fails(f)
    a = open_gate(f.c.app, **RISKY)
    done = f.ok(f.decide(a["id"], covers=COVER))
    err = done["effects"]["decision_error"]
    assert "decisions file" in err and "database" in err
    assert committed(f, DECISIONS) == _bytes(f) and b"Covers:" in _bytes(f)
    check_left_clean(f, done, step="cover")


def test_mcp_cover_entry_failure_is_cleaned_and_the_reply_has_no_path(env):
    f = env
    before = _bytes(f)
    f.ok(f.c.put(f.p + "/mcp-can-decide", json={"mcp_can_decide": True}))
    refuse_commit_of(f.repo, DECISIONS)
    a = open_gate(f.c.app, **RISKY)
    done = Mcp(f).ok("decide", project_id="demo", approval_id=a["id"], outcome="approve", reason="Checked.",
                     covers=COVER)
    assert done["status"] == "approved" and "decision" not in done["effects"]
    assert done["effects"]["decision_error"].startswith("approved, but the decision was not saved: git commit failed")
    assert _bytes(f) == before
    check_left_clean(f, done, step="cover")
    assert recorded_rows(f) == []
