"""When the plan pull request is opened and merged: the first before a task merges, then one for each phase. The push is
a real one to a bare server repository; `gh` is fake. No network, no wall clock."""

import threading
from datetime import UTC, datetime, timedelta

import pytest

from moshpit import audit, db
from moshpit.flow import plan_run
from moshpit.flow.github_merge import Memory
from tests.conftest import run_git
from tests.test_plan_merge import GREEN, Merge
from tests.test_push_caller import needs_sandbox
from tests.test_push_task import w  # noqa: F401  (w is a fixture)
from tests.waiting import WAIT_S

pytestmark = needs_sandbox
HOUR = 3600
PAUSE = "INSERT INTO dispatch_state (project_id, paused_at) VALUES ('p', 't')"


class Run(Merge):
    def __init__(self, w):  # noqa: F811
        super().__init__(w)
        self.at = datetime(2026, 1, 1, tzinfo=UTC)
        self.events = []
        self.w.sql("UPDATE task SET status = 'cancelled'")  # the task of the push world is not part of this

    def task(self, tid="P-1", status="review", item=None, on_github=1):
        self.w.sql("INSERT INTO task (project_id, id, uid, item_id, phase_id, title, status, branch, created_by, created_at,"
                   " merges_on_github) VALUES ('p', ?, ?, ?, 'build', 't', ?, ?, 'po', ?, ?)",
                   tid, db.new_uid(), item, status, f"task/{tid}", db.now(), on_github)

    def look(self, later=0, on=True, stopping=None):
        """One look of the timer. True: the tasks of the project may merge."""
        self.now[0] += later
        self.at += timedelta(seconds=later)
        return plan_run.step(self.w.conn, self.w.project, memory=self.memory, take_main=self.take_main, now=self.at,
                             bus=self, merge_on_github=on, runner=self.server, stopping=stopping)

    def publish(self, event):
        self.events.append(event)

    def merged(self):
        """The looks that open the pull request, see green checks and merge it after the quiet time."""
        return [self.look(), self.look(), self.look(later=120)]

    def page(self):
        return [e["text"] for e in plan_run.on_page(self.w.conn, self.w.project)]

    def said(self):
        return [(d["stage"], d["outcome"], d["why"]) for d in reversed(
            [e["detail"] for e in audit.list_events(self.w.conn, "p")[0] if e["action"] == plan_run.ACTION])]

    def branches(self):
        return sorted(r for r in self.w.refs() if "plan/" in r)


@pytest.fixture
def r(w):  # noqa: F811
    world = Run(w)
    world.task()
    return world


def test_the_first_pull_request_is_opened_and_merged_before_a_task_may_merge(r):
    assert r.look() is False and r.branches() == ["refs/heads/plan/1"] and r.log() == ["opened"]
    assert r.look() is False and not r.server.merges  # green has to last
    assert r.look(later=120) is True
    assert r.server.merges == [{"sha": r.sha, "merge_method": "merge"}] and r.log() == ["opened", "claimed", "merged"]
    assert r.said() == [("open", "done", "opened"), ("merge", "wait", "settling"), ("merge", "done", "merged")]
    assert r.page() == []
    calls = len(r.gh.calls)
    assert r.look(later=3 * HOUR) is True and len(r.gh.calls) == calls  # nothing is due, so nothing is read


def test_with_the_switch_off_nothing_is_called_and_tasks_do_not_wait(r):
    assert r.look(on=False) is True
    assert not r.gh.calls and r.said() == [] and r.branches() == []
    assert plan_run.on_page(r.w.conn, r.w.project) == []


def test_a_project_that_opens_no_pull_request_is_left_alone(r):
    r.w.sql("UPDATE project SET autonomy = 'supervised'")
    r.w.project["autonomy"] = "supervised"
    assert plan_run.projects(r.w.conn) == []
    assert r.look() is True and not r.gh.calls and r.said() == []  # the task merge step says by itself that it is off


def test_before_a_task_merges_on_github_nothing_is_opened(w):  # noqa: F811
    world = Run(w)
    world.task(on_github=0)
    assert plan_run.projects(w.conn) == []
    assert world.look() is False and not world.gh.calls and world.branches() == []


def test_a_github_main_that_lacks_nothing_lets_the_tasks_merge_without_a_pull_request(r):
    run_git(r.w.work, "reset", "-q", "--hard", r.w.first)
    assert r.look() is True and not r.gh.pulls and r.branches() == []
    calls = len(r.gh.calls)
    assert r.look() is True and len(r.gh.calls) == calls and r.page() == []


def test_a_change_for_a_person_stays_and_the_page_says_why(r):
    r.sha = r.commit_at(".moshpit/project.yaml")
    assert r.look() is False and r.page() == []
    assert r.look() is False
    assert r.page() == ["The plan pull request is not merged. It changes files that moshpit does not merge by itself: "
                        ".moshpit/project.yaml. A person merges it on GitHub. Task merges wait for it."]
    assert r.events[-1] == {"project_id": "p", "run_id": None, "kind": "merge", "outcome": "waiting"}
    told = len(r.said())
    assert r.look(later=3 * HOUR) is False and len(r.said()) == told and not r.server.merges  # said once
    r.server.merge(1)  # the person merges it on GitHub
    assert r.look() is True and r.page() == [] and r.log() == ["opened", "merged"]


def test_a_merge_that_github_refused_is_not_sent_again(r):
    r.server.merge_answer = "HTTP 405: Merge commits are not allowed"
    assert r.merged() == [False, False, False]
    assert r.page() == ["The plan pull request is not merged. GitHub refused the merge. The audit log has its words. "
                        "A person merges it on GitHub. Task merges wait for it."]
    r.server.merge_answer = ""
    assert r.look(later=HOUR) is False and len(r.server.merges) == 1
    r.server.merge(1)
    assert r.look() is True and r.page() == []


def test_a_refused_merge_is_not_sent_again_after_a_look_that_github_did_not_answer(r):
    r.server.merge_answer = "HTTP 405: Merge commits are not allowed"
    r.merged()
    told = r.page()
    r.server.merge_answer, r.gh.fail = "", "GET pull"
    assert r.look(later=HOUR) is False and r.page() == told  # the page keeps the refusal
    r.gh.fail = ""
    assert r.look(later=HOUR) is False and r.look(later=120) is False
    assert len(r.server.merges) == 1 and r.page() == told


def test_a_wait_is_told_after_two_hours(r):
    r.server.runs = [GREEN | {"status": "in_progress", "conclusion": None}]
    r.look()
    assert r.look() is False
    assert r.look(later=2 * HOUR - 60) is False and r.page() == []
    assert r.look(later=60) is False
    assert r.page() == ["The plan pull request is not merged after 2 hours. Checks are still running: test. "
                        "Task merges wait for it."]
    r.server.runs = [GREEN]
    r.look()
    assert r.look(later=120) is True and r.page() == []


def test_a_closed_pull_request_is_told_and_another_one_is_opened_when_main_moves(r):
    r.look()
    r.gh.close(1)
    assert r.look() is False
    assert r.page() == ["The plan pull request is not opened. It was closed on GitHub. moshpit opens another one when the "
                        "project's main changes. Task merges wait for it."]
    r.sha = r.commit_at(".moshpit/discovery/brief.md")
    assert r.look() is False and r.branches() == ["refs/heads/plan/1", "refs/heads/plan/2"] and r.page() == []
    assert r.look() is False and r.look(later=120) is True


def test_a_push_that_is_refused_is_told_and_not_tried_again_for_the_same_commit(r):
    r.commit_at(".moshpit/discovery/brief.md")
    (r.w.work / ".moshpit/discovery/brief.md").write_text("ghp_" + "a1" * 18 + "\n")
    r.commit_all()
    assert r.look() is False and r.said() == [("open", "stop", "credential")] and not r.gh.pulls
    assert r.page()[0].startswith("The plan pull request is not opened. ") and "credential" in r.page()[0]
    calls = len(r.gh.calls)
    assert r.look(later=HOUR) is False and len(r.gh.calls) == calls
    r.commit_at(".moshpit/decisions.md")
    assert r.look() is False and len(r.gh.calls) > calls  # the project's main moved: looked at again


def test_a_pause_sends_nothing(r):
    r.w.sql(PAUSE)
    assert r.look() is False and not r.gh.calls and r.said() == [] and r.branches() == []
    r.w.sql("DELETE FROM dispatch_state")
    r.look()
    r.look()
    r.w.sql(PAUSE)
    assert r.look(later=120) is False and not r.server.merges


def test_a_server_that_stops_sends_nothing(r):
    stopping = threading.Event()
    stopping.set()
    assert r.look(stopping=stopping) is False and not r.gh.calls and r.said() == []


def test_a_restart_goes_on_where_it_was(r):
    r.look()
    r.memory = Memory(clock=lambda: r.now[0])  # what a restart forgets: the quiet time
    assert r.look() is False and r.branches() == ["refs/heads/plan/1"] and len(r.gh.pulls) == 1
    assert r.look(later=120) is True
    r.memory = Memory(clock=lambda: r.now[0])
    assert r.look() is True and len(r.gh.pulls) == 1


def test_one_step_at_a_time_for_a_project(r):
    hold, reading, out = threading.Event(), threading.Event(), []
    r.gh.before["GET branch"] = lambda: (reading.set(), hold.wait(WAIT_S))
    conn = db.connect(r.w.conn.execute("PRAGMA database_list").fetchone()["file"])
    first = threading.Thread(target=lambda: out.append(plan_run.step(
        conn, r.w.project, memory=r.memory, take_main=r.take_main, now=r.at, merge_on_github=True, runner=r.server)))
    first.start()
    try:
        assert reading.wait(WAIT_S)
        calls = len(r.gh.calls)
        assert r.look() is False and len(r.gh.calls) == calls  # the second caller sends nothing
    finally:
        hold.set()
        first.join(WAIT_S)
    conn.close()
    assert out == [False] and len(r.gh.pulls) == 1


def milestone(r, mid, position, items):
    r.w.sql("INSERT INTO milestone (project_id, id, name, position) VALUES ('p', ?, ?, ?)", mid, mid, position)
    for n, item in enumerate(items):
        r.w.sql("INSERT INTO roadmap_item (project_id, id, milestone_id, title, position, spec_path) VALUES ('p', ?, ?, 't',"
                " ?, 's.md')", item, mid, n)


def test_a_later_pull_request_is_opened_once_when_a_milestone_ended(r):
    milestone(r, "M1", 0, ["R-1", "R-2"])
    milestone(r, "M2", 1, ["R-3"])
    r.w.sql("UPDATE task SET item_id = 'R-1' WHERE id = 'P-1'")
    r.task("P-2", "building", "R-2")
    r.task("P-3", "ready", "R-3")
    assert r.merged()[-1] is True
    r.sha = r.commit_at(".moshpit/decisions.md")
    r.w.sql("UPDATE task SET status = 'done' WHERE id = 'P-1'")
    calls = len(r.gh.calls)
    assert r.look() is True and len(r.gh.calls) == calls  # one item of the milestone is still open
    r.w.sql("UPDATE task SET status = 'done' WHERE id = 'P-2'")
    assert r.merged() == [True, True, True]  # tasks do not wait for a later one
    assert r.branches() == ["refs/heads/plan/1", "refs/heads/plan/2"] and r.log()[-3:] == ["opened", "claimed", "merged"]
    r.sha = r.commit_at(".moshpit/discovery/brief.md")
    calls = len(r.gh.calls)
    assert r.look() is True and len(r.gh.calls) == calls  # the next one waits for the next milestone
    r.w.sql("UPDATE task SET status = 'done' WHERE id = 'P-3'")
    assert r.merged()[-1] is True and r.branches()[-1] == "refs/heads/plan/3"


def test_a_milestone_that_ended_without_plan_changes_opens_nothing(r):
    milestone(r, "M1", 0, ["R-1"])
    r.w.sql("UPDATE task SET item_id = 'R-1' WHERE id = 'P-1'")
    r.merged()
    r.w.sql("UPDATE task SET status = 'done' WHERE status != 'cancelled'")
    assert r.look() is True and r.branches() == ["refs/heads/plan/1"]
    calls = len(r.gh.calls)
    assert r.look() is True and len(r.gh.calls) == calls  # asked once


@pytest.mark.parametrize("kept_for_later", [False, True], ids=["none", "only-kept"])
def test_without_milestones_the_later_one_is_opened_once_when_all_tasks_are_done(r, kept_for_later):
    if kept_for_later:
        milestone(r, "M1", 0, [])  # no items: it is no phase, and it ends none
    r.task("P-2", "building")
    r.merged()
    r.sha = r.commit_at(".moshpit/decisions.md")
    r.w.sql("UPDATE task SET status = 'done' WHERE id = 'P-1'")
    calls = len(r.gh.calls)
    assert r.look() is True and len(r.gh.calls) == calls
    r.w.sql("UPDATE task SET status = 'done' WHERE status != 'cancelled'")
    assert r.merged()[-1] is True and r.branches() == ["refs/heads/plan/1", "refs/heads/plan/2"]
    r.sha = r.commit_at(".moshpit/discovery/brief.md")
    calls = len(r.gh.calls)
    assert r.look() is True and len(r.gh.calls) == calls


def test_a_milestone_that_got_another_item_and_ended_again_opens_one_more(r):
    milestone(r, "M1", 0, ["R-1"])
    r.w.sql("UPDATE task SET item_id = 'R-1', status = 'done' WHERE id = 'P-1'")
    assert r.merged()[-1] is True
    r.look()  # the milestone ended: nothing to open
    milestone_item = "INSERT INTO roadmap_item (project_id, id, milestone_id, title, position, spec_path) VALUES ('p', 'R-2', 'M1', 't', 1, 's.md')"
    r.w.sql(milestone_item)
    r.task("P-2", "building", "R-2")
    r.sha = r.commit_at(".moshpit/decisions.md")
    calls = len(r.gh.calls)
    assert r.look() is True and len(r.gh.calls) == calls  # it is open again
    r.w.sql("UPDATE task SET status = 'done' WHERE id = 'P-2'")
    assert r.merged()[-1] is True and r.branches() == ["refs/heads/plan/1", "refs/heads/plan/2"]


def test_a_phase_that_ends_at_the_commit_of_a_merged_pull_request_is_asked_once(r):
    def merge(number):  # as a fast-forward: GitHub's main is now the commit itself
        r.gh.close(number, merged=True)
        return r.sha
    r.server.merge = merge
    assert r.merged()[-1] is True
    r.w.sql("UPDATE task SET status = 'done' WHERE status != 'cancelled'")
    assert r.look() is True and r.page() == []
    calls = len(r.gh.calls)
    assert r.look(later=3 * HOUR) is True and len(r.gh.calls) == calls and r.page() == []
