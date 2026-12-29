"""The merge step around the merge call: stops, refusals, lost answers and the way back."""

import json
import subprocess

import pytest

from moshpit import stops
from moshpit.flow import github_merge
from tests.test_flow import build_flow  # noqa: F401  (build_flow is a fixture)
from tests.test_github_merge import done, m, said, sql  # noqa: F401  (m is a fixture)
from tests.test_pr_ready import app  # noqa: F401  (app is a fixture)
from tests.test_push_caller import forge, needs_sandbox  # noqa: F401  (forge is a fixture)

pytestmark = needs_sandbox


def test_a_stop_while_the_merge_call_runs_leaves_the_claim_for_later(m):
    def stop():
        with m.app.flow.conn() as c:
            stops.stop_work(c, "demo", m.tid)
            c.commit()

    m.step()
    m.before["merge"] = stop
    assert m.step(later=120) == github_merge.Step("held", "stopped")
    assert dict(m.row()) == {"status": "review", "forge_state": "merging"} and len(m.merge_calls()) == 1
    sql(m, "DELETE FROM stop_work")
    assert m.step().outcome == "done" and len(m.merge_calls()) == 1


def test_a_project_stop_that_the_way_back_sees_holds_the_step(m):
    m.step()
    m.merge_answer, m.merges_anyway = "gh: Bad gateway (HTTP 502)", True
    m.step(later=120)
    with m.app.flow.conn() as c:
        got = github_merge.step(c, m.app.flow.project(c, "demo"), m.tid, bus=m.app.flow.bus, memory=github_merge.Memory(),
                                runner=m, actor_type="human", actor_id="owner", auto_review=True,
                                take_main=lambda: {"outcome": "held"})
    assert got == github_merge.Step("held", "stopped") and m.row()["forge_state"] == "merging"


def test_a_task_sent_back_while_the_merge_call_runs_is_not_done(m):
    m.step()
    m.before["merge"] = lambda: sql(m, "UPDATE task SET status = 'building'")
    assert m.step(later=120) == github_merge.Step("stop", "not_in_review") and m.row()["status"] == "building"


def test_a_claimed_commit_that_is_not_what_github_merged_stops(m):
    m.merge_answer = "gh: Bad gateway (HTTP 502)"
    m.merge_now()
    m.merge()
    m.pull["head"] = {"sha": "b" * 40}
    assert m.step() == github_merge.Step("stop", "merged_head") and m.row()["forge_state"] == "merging"


def test_checks_that_change_start_the_quiet_time_again(m):
    m.step()
    m.runs.append(said() | {"id": 2, "name": "late"})
    assert m.step(later=120).why == "settling" and m.step(later=120).outcome == "done"


def test_a_no_answer_look_starts_the_quiet_time_again(m):
    m.step()
    m.fail["status"] = "gh: no (HTTP 502)"
    m.step(later=60)
    del m.fail["status"]
    assert m.step(later=60).why == "settling"


def test_a_stop_holds_the_step_before_any_call(m):
    with m.app.flow.conn() as c:
        stops.stop_work(c, "demo", m.tid)
        c.commit()
    assert m.step() == github_merge.Step("held", "stopped") and m.calls == []


def test_a_stop_that_comes_before_the_merge_call_gives_the_claim_back(m):
    class OnceClaimed:  # the server ends between the claim and the call
        def is_set(self):
            return m.row()["forge_state"] == "merging"

    m.step()
    assert m.step(later=120, stopping=OnceClaimed()).outcome == "held" and not m.merge_calls()
    assert m.row()["forge_state"] == "pr_ready" and m.log() == ["claimed", "stopped"]


def test_a_stop_that_comes_before_the_claim_claims_nothing(m):
    def stop():
        with m.app.flow.conn() as c:
            stops.stop_work(c, "demo", m.tid)
            c.commit()

    m.step()
    m.before["branch"] = lambda: m.before.update(pull=stop)  # the last read before the claim
    assert m.step(later=120).outcome == "held" and m.log() == [] and not m.merge_calls()


@pytest.mark.parametrize("code", [405, 409, 422])
def test_a_refusal_gives_the_claim_back_and_keeps_githubs_words_in_the_log(m, code):
    m.merge_answer = f"gh: FAKE words of GitHub at /srv/fake/dir (HTTP {code})"
    assert m.merge_now() == github_merge.Step("stop", "refused")
    assert m.row()["forge_state"] == "pr_ready" and m.log() == ["claimed", "refused"]
    [row] = m.app.f.sql("SELECT detail FROM audit_event WHERE action = 'github merge' ORDER BY id DESC LIMIT 1")
    words = json.loads(row["detail"])["words"]
    assert "FAKE words" in words and "/srv/fake" not in words


LOST = {"a server error": "gh: Bad gateway (HTTP 502)", "no status": "gh: connection reset",
        "a rate limit": "gh: API rate limit exceeded (HTTP 403)"}


@pytest.mark.parametrize("words", LOST.values(), ids=LOST)
def test_a_lost_answer_of_a_merge_that_happened_is_not_merged_twice(m, words):
    m.merge_answer, m.merges_anyway = words, True
    assert m.merge_now() == github_merge.Step("wait", "no_answer") and m.row()["forge_state"] == "merging"
    assert m.step() == github_merge.Step("done", "merged") and len(m.merge_calls()) == 1
    done(m)


def test_a_lost_answer_of_a_merge_that_did_not_happen_is_tried_again(m):
    m.merge_answer = "gh: Bad gateway (HTTP 502)"
    m.merge_now()
    m.merge_answer = None
    assert m.step() == github_merge.Step("done", "merged") and len(m.merge_calls()) == 2
    assert m.log() == ["claimed", "not merged", "claimed", "merged"]


def test_a_timeout_of_the_merge_call_keeps_the_claim(m):
    def slow(argv, **kw):
        if argv[2].endswith("/merge"):
            raise subprocess.TimeoutExpired(argv, 1)
        return m(argv, **kw)

    m.step()
    assert m.step(later=120, runner=slow).why == "no_answer" and m.row()["forge_state"] == "merging"


def test_a_claimed_pull_request_that_somebody_closed_stops(m):
    m.merge_answer = "gh: Bad gateway (HTTP 502)"
    m.merge_now()
    m.pull["state"] = "closed"
    m.reviews.clear()  # closed is said at once, not after the rest was read again
    assert m.step() == github_merge.Step("stop", "closed") and m.row()["forge_state"] == "pr_ready"


def test_the_task_is_not_done_while_main_cannot_take_the_merge(m):
    wanted = m.app.f.repo / "add.py"
    # git does not track it, the merge writes there, and it appears once the call is out
    m.before["merge"] = lambda: wanted.write_text("a person's file\n")
    assert m.merge_now() == github_merge.Step("wait", "take_back")
    assert dict(m.row()) == {"status": "review", "forge_state": "merging"} and len(m.merge_calls()) == 1
    wanted.unlink()
    assert m.step().outcome == "done" and len(m.merge_calls()) == 1
    done(m)
