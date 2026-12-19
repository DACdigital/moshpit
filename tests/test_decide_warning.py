"""A decision whose note or cover entry failed to save: the approval carries a short warning for as long as it is
true, so a reload, another tab or another human sees it, and one event tells the open tabs.

The failures are real: a pre-commit hook that refuses the commit, or a SQL trigger that aborts the statement.
"""

import pytest

from tests.decide_failures import (audit_of_decision_fails, check_left_clean, committed, counter_update_fails,
                                   recorded_rows, refuse_commit_of)
from tests.test_control_mcp import Mcp
from tests.test_exception_decisions import env, raise_gate  # noqa: F401 (env is a fixture)

DECISIONS = ".moshpit/decisions.md"
RISKY = {"gate": "risky", "title": "Allow npm install", "role": "frontend-dev", "action": "Bash(npm install left-pad)"}
COVER = "risky Bash(npm install*)"
OUTSIDE = {"branch": "feat/widget", "outside_owns": ["src/shared/util.py"]}


@pytest.fixture
def events(env, monkeypatch):
    """Every event the app publishes, in order. The bus still delivers them."""
    bus = env.c.app.state.bus
    seen: list[dict] = []
    real = bus.publish

    def record(event: dict) -> None:
        seen.append(event)
        real(event)

    monkeypatch.setattr(bus, "publish", record)
    return seen


def _risky_with_failed_cover(f):
    refuse_commit_of(f.repo, DECISIONS)
    a = f.ok(f.post("/approvals", RISKY), 201)
    done = f.ok(f.decide(a["id"], note="dev deps are fine", covers=COVER))
    assert "decision_error" in done["effects"]
    return a, done


def _warning(f, aid):
    return f.ok(f.get(f"/approvals/{aid}"))["decision_warning"]


def test_the_approval_reply_carries_the_warning_after_a_failed_cover_entry(env):
    f = env
    a, done = _risky_with_failed_cover(f)
    w = _warning(f, a["id"])
    assert w and w.startswith("approved, but the decision was not saved")
    assert str(f.repo) not in w and "pre-commit" not in w and "refusing" not in w
    listed = {x["id"]: x for x in f.ok(f.get("/approvals"))["items"]}
    assert listed[a["id"]]["decision_warning"] == w


def test_the_warning_survives_a_new_session_and_is_the_same_for_another_reader(env):
    f = env
    a, done = _risky_with_failed_cover(f)
    first = _warning(f, a["id"])
    f.c.cookies.clear()  # another tab or another human: nothing carried over from the deciding request
    from tests.conftest import TEST_BASE  # ...who signs in the way a person does
    f.c.get(f.c.app.state.session.new_login_url(TEST_BASE).removeprefix(TEST_BASE), follow_redirects=False)
    assert _warning(f, a["id"]) == first


def test_the_warning_carries_the_failed_exception_entry_too(env):
    f = env
    refuse_commit_of(f.repo, DECISIONS)
    a = raise_gate(f, "merge", "Merge feat/widget: list widgets", OUTSIDE)
    f.ok(f.decide(a["id"], note="The helper change is small."))
    assert _warning(f, a["id"]).startswith("approved, but the exception decision was not saved")


def test_the_warning_says_which_part_is_missing_when_git_committed_the_entry(env):
    f = env
    audit_of_decision_fails(f)
    a = f.ok(f.post("/approvals", RISKY), 201)
    f.ok(f.decide(a["id"], covers=COVER))
    w = _warning(f, a["id"])
    assert "decisions file" in w and "database" in w


def test_a_clean_approval_has_no_warning(env):
    f = env
    a = f.ok(f.post("/approvals", RISKY), 201)
    done = f.ok(f.decide(a["id"], covers=COVER))
    assert "decision_error" not in done["effects"]
    assert _warning(f, a["id"]) is None


def _mcp_decide(f, aid):
    return Mcp(f).ok("decide", project_id="demo", approval_id=aid, outcome="approve", reason="Checked.", covers=COVER)


def _mcp_risky_with_failed_cover(f):
    """A human decision is final; an MCP decision can be reversed, so the clearing of the warning is tested there."""
    f.ok(f.c.put(f.p + "/mcp-can-decide", json={"mcp_can_decide": True}))
    refuse_commit_of(f.repo, DECISIONS)
    a = f.ok(f.post("/approvals", RISKY), 201)
    assert "decision_error" in _mcp_decide(f, a["id"])["effects"]
    return a


def test_a_reverse_clears_the_warning(env):
    """A decided approval cannot be decided again, so there is no retry. A reverse undoes the decision (the approval
    ends as `reversed`), and then the warning about the decision's missing entry no longer applies."""
    f = env
    a = _mcp_risky_with_failed_cover(f)
    assert _warning(f, a["id"])
    f.ok(f.post(f"/approvals/{a['id']}/reverse", {"note": "again"}))
    assert _warning(f, a["id"]) is None
    assert f.ok(f.get(f"/approvals/{a['id']}"))["status"] == "reversed"


def test_one_event_tells_the_open_tabs_about_a_failed_step(env, events):
    f = env
    a, _ = _risky_with_failed_cover(f)
    failed = [e for e in events if e.get("event") == "step_failed"]
    assert len(failed) == 1
    e = failed[0]
    assert e["kind"] == "approval" and e["approval_id"] == a["id"] and e["project_id"] == f.sql("SELECT id FROM project")[0]["id"]
    assert e["approval"]["decision_warning"] == _warning(f, a["id"])
    assert str(f.repo) not in str(e)


def test_no_step_event_when_every_step_works(env, events):
    f = env
    a = f.ok(f.post("/approvals", RISKY), 201)
    f.ok(f.decide(a["id"], covers=COVER))
    assert [e for e in events if e.get("event") == "step_failed"] == []


def test_a_clean_decide_after_a_failed_one_sends_no_event_of_its_own(env, events):
    """One approval's cover step fails; a second approval is decided cleanly. Exactly one step_failed event exists,
    and it is for the first approval."""
    f = env
    refuse_commit_of(f.repo, DECISIONS)
    first = f.ok(f.post("/approvals", RISKY), 201)
    f.ok(f.decide(first["id"], covers=COVER))
    (f.repo / ".git" / "hooks" / "pre-commit").unlink()  # the commit works again
    second = f.ok(f.post("/approvals", {**RISKY, "action": "Bash(npm install lodash)"}), 201)
    done = f.ok(f.decide(second["id"], covers="risky Bash(npm install lodash)"))
    assert "decision_error" not in done["effects"]
    failed = [e for e in events if e.get("event") == "step_failed"]
    assert len(failed) == 1 and failed[0]["approval_id"] == first["id"]
    assert _warning(f, second["id"]) is None and _warning(f, first["id"])


# The cover entry: a failing counter, and a failing audit row over MCP.

def test_http_cover_entry_failure_of_the_counter_update_is_cleaned(env):
    f = env
    before = (f.repo / DECISIONS).read_bytes()
    counter_update_fails(f)  # the seeded entries are above the counter, so the cover entry moves it with an UPDATE
    a = f.ok(f.post("/approvals", RISKY), 201)
    done = f.ok(f.decide(a["id"], covers=COVER))
    assert done["status"] == "approved" and "decision" not in done["effects"]
    assert done["effects"]["decision_error"].startswith("approved, but the decision was not saved: ")
    assert (f.repo / DECISIONS).read_bytes() == before and committed(f, DECISIONS) == before
    check_left_clean(f, done, step="cover")
    assert recorded_rows(f) == []
    assert f.sql("SELECT value FROM counter WHERE name = 'decision'") in ([], [{"value": 0}])


def test_mcp_cover_entry_with_a_failing_audit_row_keeps_the_committed_file(env):
    f = env
    f.ok(f.c.put(f.p + "/mcp-can-decide", json={"mcp_can_decide": True}))
    audit_of_decision_fails(f)
    a = f.ok(f.post("/approvals", RISKY), 201)
    done = Mcp(f).ok("decide", project_id="demo", approval_id=a["id"], outcome="approve", reason="Checked.",
                     covers=COVER)
    err = done["effects"]["decision_error"]
    assert "decisions file" in err and "database" in err
    on_disk = (f.repo / DECISIONS).read_bytes()
    assert b"Covers:" in on_disk and committed(f, DECISIONS) == on_disk
    check_left_clean(f, done, step="cover")
    assert recorded_rows(f) == []
