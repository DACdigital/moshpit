"""A merge that the lead decides after a mobile check follows the same rule as every merge: an approval that counts, green
checks on exactly the commit that is merged, and the lead sees what changed since the review."""

import json

import pytest

from moshpit import audit, db
from moshpit.gates import approvals
from tests.flow_env import commit_in
from tests.test_lead_mobile_merge import _gate, _lead_approves, build_flow, fake  # noqa: F401  (build_flow and fake are fixtures)


def _refused(f, a: dict) -> str:
    """The lead says yes and nothing is merged. Returns the code of the reason."""
    before = f.git("rev-parse", "main")
    _lead_approves(f, a)
    assert f.git("rev-parse", "main") == before
    rows = f.sql("SELECT detail FROM audit_event WHERE object_id = ? AND action = ?", a["id"], approvals.STEP_FAILED)
    return json.loads(rows[-1]["detail"])["code"]


def test_a_commit_after_the_gate_is_not_merged_on_that_yes_and_the_next_gate_shows_it(build_flow, fake):  # noqa: F811
    f = build_flow
    tid, a = _gate(f, "autonomous", "auto")
    f.c.app.state.flow.auto_merge_request = True
    commit_in(f.task(tid)["worktree_path"], {"late.py": "Y = 2\n"})
    assert _refused(f, a) == "BRANCH_MOVED"
    new, = f.until(lambda: [g for g in f.approvals("merge") if g["id"] != a["id"] and g["status"] == "open"], "the next gate")
    assert new["mode"] == "lead" and new["payload"]["mobile_checked"] is True
    assert new["payload"]["since_review"]["files"] == ["late.py"]
    _lead_approves(f, new)
    f.wait_task(tid, "done")
    assert f.git("show", "main:late.py") == "Y = 2"
    assert len(f.get(f"/tasks/{tid}/checks").json()["reviews"]) == 1


@pytest.mark.parametrize("what, code", [("red checks", "CHECKS_REQUIRED"), ("changes asked for", "REVIEW_CHANGES"),
                                        ("sent back after the review", "REVIEW_REQUIRED")])
def test_the_yes_of_the_lead_needs_green_checks_and_an_approval_that_counts(build_flow, fake, what, code):  # noqa: F811
    f = build_flow
    tid, a = _gate(f, "autonomous")
    with db.connect(f.c.app.state.db_path) as c:
        if what == "red checks":
            c.execute("UPDATE test_result SET outcome = 'fail'")
        elif what == "changes asked for":
            c.execute("UPDATE review SET verdict = 'changes'")
        else:
            audit.record(c, "demo", "changed task status", "task", tid, {"from": "review", "to": "building", "via": "send back"},
                         actor_type="human", actor_id="po")
        c.commit()
    assert _refused(f, a) == code
