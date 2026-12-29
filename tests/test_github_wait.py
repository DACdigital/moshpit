"""The merge step runs by itself: after the merge gate and then on a timer. After two hours of waiting, and at a stop, the
project page says why. The repository on the server is a real bare one; `gh` is fake. No network, no wall clock."""

import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from moshpit import stops
from moshpit.flow import github_merge, github_wait, merge
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from tests.test_flow import build_flow  # noqa: F401  (build_flow is a fixture)
from tests.test_github_merge import Server, said
from tests.test_push_task import run_git
from tests.test_merge_on_github import approved_at_the_gate
from tests.test_pr_ready import app  # noqa: F401  (app is a fixture)
from tests.test_push_caller import forge, needs_sandbox  # noqa: F401  (forge is a fixture)
from tests.waiting import WAIT_S

pytestmark = needs_sandbox

HOUR = 3600


@pytest.fixture
def m(app):  # noqa: F811
    """A task built to merge on GitHub at its open gate, moshpit's review posted. `decide` approves the gate."""
    tid, gate_id = approved_at_the_gate(app, on=True)
    server = Server(app, tid)
    server.runs = [said("queued", None)]
    seconds, later = [1000.0], [timedelta()]
    flow = app.flow
    flow.pr_runner = server
    flow.github_clock = lambda: seconds[0]
    flow.github_now = lambda: datetime.now(UTC) + later[0]
    with flow.conn() as c:
        c.execute("INSERT INTO review_post (project_id, review_uid, task_id, pr, github_review_id, created_at)"
                  " SELECT r.project_id, r.uid, r.task_id, t.pr_number, 99, r.created_at FROM review r JOIN task t"
                  " ON t.project_id = r.project_id AND t.id = r.task_id WHERE r.task_id = ?", (tid,))
        c.commit()

    def look(after=0):
        seconds[0] += after
        later[0] += timedelta(seconds=after)
        app.f.c.portal.call(flow.github_pass)
        app.idle()

    def decide():
        out = app.f.ok(app.f.decide(gate_id))
        app.idle()
        return out

    server.look, server.decide, server.tid, server.gate_id = look, decide, tid, gate_id
    server.page = lambda: [e["text"] for e in app.f.ok(app.f.c.get("/v1/projects/demo/next"))["merge_waits"]
                           if e["id"] == tid]
    server.status = lambda: app.f.sql("SELECT status FROM task WHERE id = ?", tid)[0]["status"]
    return server


def test_the_approval_starts_the_merge_and_the_timer_finishes_it(m):
    out = m.decide()
    assert out["effects"]["merge"] == {"outcome": "github"}
    assert [end for end, _ in m.calls]  # the first look went without a timer
    assert not m.app.f.sql("SELECT 1 FROM audit_event WHERE action = ?", approvals.STEP_FAILED)
    m.runs = [said()]
    m.look()
    assert m.status() == "review"  # green has to last
    m.look(after=120)
    assert m.status() == "done" and m.merge_calls() == [{"sha": m.sha, "merge_method": "merge"}]
    assert m.page() == []
    kept = m.app.f.sql("SELECT json_extract(detail, '$.outcome') AS o FROM audit_event WHERE action = ?",
                       github_wait.ACTION)
    assert {r["o"] for r in kept} == {"wait"}  # what is done is not kept as a wait
    calls = len(m.calls)
    m.look(after=3 * HOUR)
    assert len(m.calls) == calls and m.page() == []  # a task that is done waits for nothing


def test_nothing_is_read_before_the_gate_is_approved(m):
    m.look(after=3 * HOUR)
    assert not m.calls and m.page() == []


def test_the_first_look_after_a_long_gap_does_not_tell_that_checks_just_settle(m):
    m.app.flow.merge_on_github = False
    m.app.f.c.portal.call(m.app.flow.stop_github_timer)
    m.runs = [said()]
    m.app.flow.github_now = lambda: datetime.now(UTC) + timedelta(hours=3)
    m.app.flow.merge_on_github = True
    m.decide()
    assert m.page() == [] and not m.merge_calls()


def test_one_step_at_a_time_for_a_project(m):
    hold, reading = threading.Event(), threading.Event()
    m.before["pull"] = lambda: (reading.set(), hold.wait(WAIT_S))
    m.app.f.ok(m.app.f.decide(m.gate_id))
    assert reading.wait(WAIT_S)
    m.app.f.c.portal.call(m.app.flow.github_pass)
    hold.set()
    m.app.idle()
    assert [end for end, _ in m.calls].count("pull") == 1


def test_the_person_is_told_after_two_hours_and_once(m):
    m.decide()
    m.look(after=2 * HOUR - 60)
    assert m.page() == []
    m.look(after=60)
    [text] = m.page()
    assert "2 hours" in text and "test" in text
    m.look(after=60)
    told = m.app.f.sql("SELECT json_extract(detail, '$.told') AS told FROM audit_event WHERE action = ?",
                       github_wait.ACTION)
    assert sum(r["told"] for r in told) == 1 and m.page() == [text]


def test_a_failed_check_is_told_at_once_and_is_not_asked_again(m):
    m.runs = [said(conclusion="failure")]
    m.decide()
    [text] = m.page()
    assert "failed" in text and "test" in text
    asked = len(m.calls)
    m.look(after=HOUR)
    assert len(m.calls) == asked and m.page() == [text]


def test_a_refused_merge_is_read_again_before_the_person_is_told(m):
    m.runs, m.merge_answer = [said()], "gh: Head branch was modified (HTTP 405)"
    m.decide()
    m.look(after=120)
    assert len(m.merge_calls()) == 1 and m.page() == []
    m.look(after=60)
    assert len(m.merge_calls()) == 2
    [text] = m.page()
    assert "refused" in text
    m.look(after=60)
    assert len(m.merge_calls()) == 2


def test_a_refusal_because_a_person_merged_it_takes_the_merge_over(m):
    m.runs, m.merge_answer, m.merges_anyway = [said()], "gh: not mergeable (HTTP 405)", True
    m.decide()
    m.look(after=120)
    m.look(after=60)
    assert m.status() == "done" and m.page() == [] and len(m.merge_calls()) == 1


def test_a_stopped_task_is_left_alone(m):
    m.decide()
    with m.app.flow.conn() as c:
        stops.stop(c, "demo", stops.PROJECT)
        c.commit()
    calls = len(m.calls)
    m.look(after=3 * HOUR)
    assert len(m.calls) == calls and m.page() == []


def test_switched_off_the_timer_does_nothing(m):
    m.decide()
    m.app.flow.merge_on_github = False
    calls = len(m.calls)
    m.look(after=3 * HOUR)
    assert len(m.calls) == calls


def test_a_local_rule_that_refuses_is_on_the_gate_card_and_stops_the_timer(m):
    m.decide()
    with m.app.flow.conn() as c:
        c.execute("UPDATE review SET verdict = 'changes' WHERE task_id = ?", (m.tid,))
        c.commit()
    m.look(after=60)
    [text] = m.page()
    assert "review" in text and text.endswith(".") and not text.endswith("..")
    assert m.app.f.sql("SELECT 1 FROM audit_event WHERE action = ? AND object_id = ?", approvals.STEP_FAILED, m.gate_id)
    calls = len(m.calls)
    m.look(after=60)
    assert len(m.calls) == calls


def test_the_timer_of_the_server_looks_by_itself(m):
    flow = m.app.flow
    m.app.f.c.portal.call(flow.stop_github_timer)
    m.decide()
    m.calls.clear()
    m.app.f.c.portal.call(flow.start_github_timer)
    m.app.f.until(lambda: m.calls, "the timer read GitHub")
    m.app.idle()
    m.app.f.c.portal.call(flow.stop_github_timer)


def test_a_step_that_breaks_is_tried_again_at_the_next_look(m, caplog):
    memory, m.app.flow.github_memory, m.runs = m.app.flow.github_memory, None, [said()]
    m.decide()
    assert "on GitHub did not run" in caplog.text
    m.app.flow.github_memory = memory
    m.look()
    m.look(after=120)
    assert m.status() == "done"


@pytest.mark.parametrize("merged", [True, False], ids=["merged", "waiting"])
def test_builders_that_wait_for_tests_go_on_only_when_the_tests_are_merged(m, monkeypatch, merged):
    told, publish = [], m.app.flow.bus.publish
    monkeypatch.setattr(m.app.flow.bus, "publish", lambda e: (told.append(e["kind"]), publish(e)))
    with m.app.flow.conn() as c:
        c.execute("UPDATE task SET role_id = 'test-agent', item_id = 'R-1' WHERE id = ?", (m.tid,))
        c.commit()
    if merged:
        m.runs = [said()]
    m.decide()
    m.look(after=120)
    assert ("acceptance" in told) is merged


PASSING = ("REPO_DIRTY", "WRONG_BRANCH", "GIT_FAILED", "MERGE_SCAN_FAILED", "MERGE_CHECK_ERROR")


@pytest.mark.parametrize(("code", "outcome"), [*((c, "wait") for c in PASSING), ("REVIEW_CHANGES", "stop"),
                                               ("GIT_COMMONDIR", "stop")])
def test_which_local_refusals_are_tried_again(code, outcome):
    assert github_wait.refusal(code) == outcome


@pytest.mark.parametrize(("why", "names", "outcome"), [("merge_check", ("error",), "wait"),
                                                       ("merge_check", ("tests_fail",), "stop"),
                                                       ("failed", ("error",), "stop")])
def test_a_merge_check_that_could_not_run_is_tried_again(why, names, outcome):
    assert github_wait.settled(github_merge.Step("stop", why, names)).outcome == outcome


def test_a_passing_refusal_is_told_at_once_and_merged_once_it_is_over(m):
    m.decide()
    tracked = m.app.f.repo / "README.md"
    was = tracked.read_text()
    tracked.write_text("changed by hand\n")
    m.runs = [said()]
    m.look()
    [text] = m.page()
    assert "uncommitted changes" in text and "tries again" in text and "2 hours" not in text
    assert not m.app.f.sql("SELECT 1 FROM audit_event WHERE action = ?", approvals.STEP_FAILED)
    tracked.write_text(was)
    m.look()
    assert m.page() == []  # no longer waiting on the person, and not yet two hours
    m.look(after=120)
    assert m.status() == "done"


def test_a_task_whose_gate_was_replaced_meanwhile_is_not_stepped(m):
    with m.app.flow.conn() as c:
        for table, key, new in (("task", "id", "T-99"), ("approval", "id", "AP-99")):
            old = m.tid if table == "task" else m.gate_id
            c.execute(f"CREATE TEMP TABLE copy AS SELECT * FROM {table} WHERE {key} = ?", (old,))
            c.execute(f"UPDATE copy SET {key} = ?, uid = 'u99'", (new,))
            if table == "approval":
                c.execute("UPDATE copy SET task_id = 'T-99', status = 'approved', decided_at = created_at")
            c.execute(f"INSERT INTO {table} SELECT * FROM copy")
            c.execute("DROP TABLE copy")
        c.commit()

    def withdraw():
        with m.app.flow.conn() as c:
            c.execute("UPDATE approval SET status = 'withdrawn' WHERE id = 'AP-99'")
            c.commit()

    m.before["pull"] = withdraw
    m.decide()
    assert not m.app.f.sql("SELECT 1 FROM audit_event WHERE action = ? AND object_id = 'T-99'", github_wait.ACTION)


def test_a_restart_keeps_the_approval_of_a_waiting_merge(m):
    m.decide()
    m.app.f.c.portal.call(m.app.flow._after_boot)
    m.app.idle()
    assert [r["status"] for r in m.app.f.sql("SELECT status FROM approval WHERE gate = 'merge'")] == ["approved"]


def test_a_restart_asks_again_for_a_commit_made_after_the_approval(m):
    m.decide()
    with m.app.flow.conn() as c:
        work = c.execute("SELECT worktree_path FROM task WHERE id = ?", (m.tid,)).fetchone()[0]
    (Path(work) / "later.txt").write_text("later\n")
    run_git(work, "add", "later.txt")
    run_git(work, "-c", "user.name=a", "-c", "user.email=a@localhost", "commit", "-qm", "later")
    m.app.f.c.portal.call(m.app.flow._after_boot)
    m.app.idle()
    assert len(m.app.f.sql("SELECT 1 FROM approval WHERE gate = 'merge'")) == 2


def test_two_projects_with_the_same_task_id_each_have_their_own_quiet_time(m):
    now = [0.0]
    m.app.flow.github_clock = lambda: now[0]
    for project, snapshot in (("a", ("one",)), ("b", ("two",))):
        assert m.app.flow.github_memory(project).unchanged_for("T-1", snapshot) == 0
    now[0] = 120
    for project, snapshot in (("a", ("one",)), ("b", ("two",))):
        assert m.app.flow.github_memory(project).unchanged_for("T-1", snapshot) == 120


# what the task and a newer gate say -> is the task waited for
DUE = {
    "built to merge there, no pull request yet": ("UPDATE task SET pr_number = NULL, merges_on_github = 1", True),
    "has a pull request only": ("UPDATE task SET merges_on_github = 0", True),
    "neither": ("UPDATE task SET pr_number = NULL, merges_on_github = 0", False),
    "a newer gate is open": ("INSERT INTO approval (project_id, id, uid, gate, title, task_id, payload, configured_mode,"
                             " mode, status, created_at) SELECT project_id, 'AP-98', 'u98', gate, title, task_id, payload,"
                             " configured_mode, mode, 'open', created_at FROM approval WHERE gate = 'merge'", False),
}


def test_which_tasks_are_waited_for(m):
    m.decide()
    with m.app.flow.conn() as c:
        assert [t["id"] for t in github_wait.due(c)] == [m.tid]
        assert github_wait.due(c, "another") == []
        for name, (change, waited) in DUE.items():
            c.execute(change)
            assert bool(github_wait.due(c, "demo")) is waited, name
            c.rollback()


def test_a_person_who_was_told_still_sees_it_while_the_checks_settle(m):
    m.decide()
    m.look(after=2 * HOUR)
    assert m.page()
    m.runs = [said()]
    m.look(after=60)
    [text] = m.page()
    assert "unchanged for two minutes" in text


@pytest.mark.parametrize(("outcome", "why", "merged"), [
    *(("wait", why, False) for why in ("off", "no_pull_request", "main", "review", "unreadable", "running", "empty",
                                       "settling", "draft", "changed", "github", "no_answer", "refused_once")),
    *(("stop", why, False) for why in ("failed", "merge_check", "refused", "head_moved", "base", "closed",
                                       "not_in_review", "rule")),
    ("wait", "take_back", True), ("stop", "newer_work", True), ("stop", "merged_base", True), ("stop", "merged_head", True),
    ("stop", "merged_rule", True), ("wait", "merged_rule", True)])
def test_no_text_says_not_merged_of_what_github_has_merged(outcome, why, merged):
    text = github_wait.text({"outcome": outcome, "why": why, "names": []})
    assert ("Not merged" in text) is not merged and ("merged on GitHub" in text) if merged else "Not merged" in text


INTO_ANOTHER = "It is merged on GitHub, but into another branch than the project's main branch."
ANOTHER_COMMIT = "It is merged on GitHub, but at another commit than the approved one."


@pytest.mark.parametrize(("change", "text"), [
    ({"base": {"ref": "other"}}, INTO_ANOTHER), ({"head": {"sha": "0" * 40}}, ANOTHER_COMMIT)], ids=["base", "head"])
def test_a_person_merged_something_else_than_was_approved(m, change, text):
    m.decide()
    m.merge()
    m.pull |= change
    m.look(after=60)
    assert m.page() == [text]


def test_the_merge_call_happened_and_the_pull_request_is_at_another_commit(m):
    m.decide()
    m.runs, m.merge_answer = [said()], "gh: Bad gateway (HTTP 502)"
    m.look()
    m.look(after=120)
    assert m.merge_calls()
    m.merge()
    m.pull["head"] = {"sha": "0" * 40}
    m.look(after=60)
    assert m.page() == [ANOTHER_COMMIT]


@pytest.mark.parametrize(("code", "text"), [
    ("REPO_DIRTY", "It is merged on GitHub. FAKE reason. moshpit tries again every minute."),
    ("REVIEW_CHANGES", "It is merged on GitHub, but a rule of moshpit refuses to finish the task: FAKE reason.")])
def test_a_rule_refuses_to_take_over_what_a_person_merged(m, monkeypatch, code, text):
    def refuse(*a, **kw):
        raise GateError(409, code, "FAKE reason.")

    m.decide()
    m.merge()
    monkeypatch.setattr(merge, "require_review", refuse)
    m.look(after=60)
    assert m.page() == [text]
    card = m.app.f.sql("SELECT json_extract(detail, '$.message') AS m FROM audit_event WHERE action = ?",
                       approvals.STEP_FAILED)
    assert not any("not merged" in r["m"] for r in card)
    assert bool(card) is (code == "REVIEW_CHANGES")


def test_git_failing_right_after_the_merge_call_does_not_say_not_merged(m, monkeypatch):
    def fail(*a, **kw):
        raise GateError(409, "GIT_FAILED", "FAKE reason.")

    m.decide()
    m.runs = [said()]
    m.look()
    monkeypatch.setattr(github_merge, "git", fail)
    m.look(after=120)
    assert m.merge_calls() and m.page() == ["It is merged on GitHub. FAKE reason. moshpit tries again every minute."]


def _copy_to(c, table, where, project):
    for row in c.execute(f"SELECT * FROM {table} WHERE {where}").fetchall():
        new = {**dict(row), ("id" if table == "project" else "project_id"): project}
        if "uid" in new:
            new["uid"] = f"{new['uid']}-{project}"
        c.execute(f"INSERT INTO {table} ({', '.join(new)}) VALUES ({', '.join('?' * len(new))})", list(new.values()))


def test_the_pass_gives_two_projects_with_the_same_task_id_their_own_quiet_time(m, monkeypatch):
    m.decide()
    with m.app.flow.conn() as c:
        _copy_to(c, "project", "id = 'demo'", "other")
        _copy_to(c, "task", f"project_id = 'demo' AND id = '{m.tid}'", "other")
        _copy_to(c, "approval", f"project_id = 'demo' AND id = '{m.gate_id}'", "other")
        c.commit()
    seen: dict[str, float] = {}

    def step(conn, project, tid, *, memory, **kw):
        seen[project["id"]] = memory.unchanged_for(tid, (project["id"],))
        return github_merge.Step("wait", "running")

    monkeypatch.setattr(github_merge, "step", step)
    m.look()
    m.look(after=120)
    assert seen == {"demo": 120, "other": 120}
