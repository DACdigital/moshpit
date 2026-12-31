"""The last change on a done review's page: the newest applied change per agent and its number over the tasks since.

One test per row of the B5 case table (lead-notes/qwen-medium/B5-365-helped.md). The line is computed
by moshpit when the review is read: nothing is stored, no schema or writer change.
"""

import json

import pytest

from moshpit import appraisal_store, run_time
from tests.test_appraisal_numbers import check, done, review
from tests.test_time_api import add, at, client, run, task  # noqa: F401  (client is a fixture)

T = run_time.seconds(at(0))
DAY = 86400
PATH = "/v1/projects/demo/appraisals"
APPLIED = 100  # seconds after the test clock's start: when the change was applied
UNTIL = DAY  # the review ends a day after the test clock's start
START = 200  # the first build run of every task in the window starts here


def review_of(c, subject="crew", until=UNTIL, state="done"):
    """A review row; state 'done' is the only one that answers a line. `until` is seconds after the clock's start."""
    aid = appraisal_store.add(c.db, "demo", subject, "all", None, T + until, state, "kit", {})
    c.db.commit()  # a route reads through a connection of its own: the row must be committed to be seen
    return aid


def proposal_of(c, aid, agent="A-05", kind="model", target="first_pass", value=0.4, state="accepted",
                approval_id=None, applied_at=None, section="problems", item=0):
    """An accepted (by default) change proposal of a review, as take_report stores it."""
    add(c, "appraisal_proposal", appraisal_id=aid, section=section, item=item, agent=agent, kind=kind,
        text="t", reason="r", target=target, target_value=value, state=state, approval_id=approval_id,
        applied_at=applied_at)


def gate_of(c, aid, agent="A-05", status="approved", decided=None):
    """A role gate: an approved one carries the moment its change became applied."""
    add(c, "approval", id=aid, uid=aid, gate="role", title=f"gate {aid}", agent_id=agent, payload="{}",
        configured_mode="human", mode="human", status=status,
        decided_at=at(decided) if decided is not None else None, created_at=at(0))


def stuck_of(c, aid, agent, tid, when, **payload):
    add(c, "approval", id=aid, uid=aid, gate="stuck", title=f"stuck {aid}", agent_id=agent, task_id=tid,
        payload=json.dumps(payload), configured_mode="human", mode="human", created_at=at(when))


def window_of(c, agent="A-05", n=5, start=START, verdicts=None, prefix="T"):
    """n done tasks of the agent, each with its first build run started `start` + i; reviews per verdict."""
    tids = []
    for i in range(n):
        tid = f"{prefix}-{i + 1}"
        done(c, tid, agent, start + i + 10)
        run(c, f"{agent}.{i}", agent, start + i, start + i + 60, tid)
        tids.append(tid)
        if verdicts and verdicts[i]:
            review(c, f"rv-{tid}", tid, verdicts[i], start + i + 30)
    return tids


def line(c, aid):
    """The last_change answer of a review read."""
    got = c.get(f"{PATH}/{aid}")
    assert got.status_code == 200, got.text
    return got.json()["last_change"]


def entry(agent="A-05", kind="model", target="first_pass", before=0.4, after=1.0, early=False):
    return {"agent": agent, "kind": kind, "target": target, "before": before, "after": after, "early": early}


# --- what counts as applied -------------------------------------------------


def test_an_applied_change_shows_the_number_since_the_change(client):
    aid = review_of(client)
    gate_of(client, "AP-1", decided=APPLIED)
    proposal_of(client, aid, kind="agent_text", approval_id="AP-1")
    window_of(client, verdicts=["approve"] * 5)
    assert line(client, aid) == [entry(kind="agent_text")]


def test_a_role_text_change_is_measured_for_the_agent_it_names(client):
    aid = review_of(client)
    gate_of(client, "AP-1", decided=APPLIED)
    proposal_of(client, aid, kind="role_text", approval_id="AP-1")
    window_of(client, verdicts=["approve"] * 5)
    assert line(client, aid) == [entry(kind="role_text")]


def test_a_task_mix_change_is_the_last_change(client):
    aid = review_of(client)
    proposal_of(client, aid, kind="task_mix", applied_at=at(APPLIED), target="stuck", value=1)
    window_of(client)
    assert line(client, aid) == [entry(kind="task_mix", target="stuck", before=1.0, after=0)]


@pytest.mark.parametrize("kind, state", [("agent_text", "open"), ("model", "rejected"), ("none", "accepted")],
                         ids=["open", "rejected", "kind none"])
def test_nothing_applied_gives_no_line(client, kind, state):
    aid = review_of(client)
    proposal_of(client, aid, kind=kind, state=state, applied_at=None)
    window_of(client)
    assert line(client, aid) == []


def test_a_rejected_proposal_with_a_stamped_time_gets_no_line(client):
    """The state filter: only accepted proposals count, a rejected proposal's applied time means nothing."""
    aid = review_of(client)
    proposal_of(client, aid, kind="model", state="rejected", applied_at=at(APPLIED))
    window_of(client, verdicts=["approve"] * 5)
    assert line(client, aid) == []


def test_a_change_of_no_kind_gets_no_line_even_when_its_gate_approved(client):
    """The kind filter: 'none' changes nothing, so no line even with an approved gate behind it."""
    aid = review_of(client)
    gate_of(client, "AP-1", decided=APPLIED)
    proposal_of(client, aid, kind="none", approval_id="AP-1")
    window_of(client, verdicts=["approve"] * 5)
    assert line(client, aid) == []


def test_a_text_change_waiting_at_its_gate_is_not_applied(client):
    aid = review_of(client)
    gate_of(client, "AP-1", status="open")
    proposal_of(client, aid, kind="agent_text", approval_id="AP-1")
    window_of(client)
    assert line(client, aid) == []


@pytest.mark.parametrize("status", ["rejected", "withdrawn", "expired"], ids=["rejected", "withdrawn", "expired"])
def test_a_gate_that_refused_the_change_gives_no_line(client, status):
    aid = review_of(client)
    gate_of(client, "AP-1", status=status, decided=APPLIED)
    proposal_of(client, aid, kind="role_text", approval_id="AP-1")
    window_of(client)
    assert line(client, aid) == []


def test_an_undone_gate_falls_back_to_an_older_applied_change(client):
    aid = review_of(client)
    gate_of(client, "AP-2", status="reversed", decided=300)
    proposal_of(client, aid, item=1, kind="agent_text", approval_id="AP-2")
    proposal_of(client, aid, item=0, kind="model", applied_at=at(APPLIED))
    window_of(client, verdicts=["approve"] * 5)
    assert line(client, aid) == [entry()]


def test_two_applied_changes_show_the_latest(client):
    aid = review_of(client)
    proposal_of(client, aid, item=0, kind="model", applied_at=at(APPLIED))
    proposal_of(client, aid, item=1, kind="task_mix", applied_at=at(400), target="stuck", value=1)
    window_of(client, start=500, verdicts=["approve"] * 5)  # the tasks started after the latest change
    assert line(client, aid) == [entry(kind="task_mix", target="stuck", before=1.0, after=0)]


def test_the_order_is_the_applied_time_not_the_review(client):
    """The older review's text change wins when its gate was approved after a newer review's change landed."""
    old = review_of(client)
    new = review_of(client)
    gate_of(client, "AP-1", decided=400)
    proposal_of(client, old, item=0, kind="agent_text", approval_id="AP-1")
    proposal_of(client, new, item=0, kind="model", applied_at=at(200))
    window_of(client, start=500, verdicts=["approve"] * 5)  # the tasks started after both changes
    assert line(client, old) == [entry(kind="agent_text")]


def test_a_review_that_ended_before_the_change_has_no_line(client):
    aid = review_of(client, until=50)
    proposal_of(client, aid, kind="model", applied_at=at(APPLIED))
    window_of(client)
    assert line(client, aid) == []
    assert line(client, aid) == []  # read again: still none


# --- who gets a line --------------------------------------------------------


def test_a_retired_agent_gets_no_line(client):
    aid = review_of(client)
    proposal_of(client, aid, kind="model", applied_at=at(APPLIED))
    window_of(client)
    client.db.execute("UPDATE agent SET def_status = 'retired' WHERE id = 'A-05'")
    client.db.commit()
    got = client.get(f"{PATH}/{aid}")
    assert got.json()["last_change"] == []
    assert "A-05" not in got.text


def test_an_agent_gone_from_the_project_gets_no_line(client):
    aid = review_of(client)
    proposal_of(client, aid, agent="A-99", kind="model", applied_at=at(APPLIED))
    window_of(client, agent="A-99", prefix="U")
    got = client.get(f"{PATH}/{aid}")
    assert got.json()["last_change"] == []
    assert "A-99" not in got.text


def test_a_proposal_naming_the_writer_gets_no_line(client):
    """The appraiser writes the review: a change proposed for it gets no line of its own."""
    aid = review_of(client)
    add(client, "agent", project_id="demo", id="A-20", uid="w-20", role_id="appraiser", stage_name="The appraiser",
        def_status="active", created_by="kit", created_at=at(0))
    proposal_of(client, aid, agent="A-20", kind="model", applied_at=at(APPLIED))
    window_of(client, verdicts=["approve"] * 5)
    assert line(client, aid) == []


def test_a_single_agents_review_shows_only_that_agents_line(client):
    """Both agents have applied changes in the crew review; read of A-05 shows only A-05."""
    crew = review_of(client)
    proposal_of(client, crew, item=0, agent="A-05", kind="model", applied_at=at(APPLIED))
    proposal_of(client, crew, item=1, agent="A-06", kind="model", applied_at=at(APPLIED))
    window_of(client, prefix="T", verdicts=["approve"] * 5)
    window_of(client, agent="A-06", prefix="U", verdicts=["approve"] * 5)
    aid = review_of(client, subject="A-05")
    assert line(client, aid) == [entry()]


def test_a_crew_review_shows_one_line_per_agent(client):
    aid = review_of(client)
    proposal_of(client, aid, item=0, agent="A-05", kind="model", applied_at=at(APPLIED))
    proposal_of(client, aid, item=1, agent="A-06", kind="model", applied_at=at(APPLIED))
    window_of(client, prefix="T", verdicts=["approve"] * 5)
    window_of(client, agent="A-06", prefix="U", verdicts=["approve"] * 5)
    assert line(client, aid) == [entry(), entry(agent="A-06")]


def test_a_great_proposal_belongs_to_the_agent_it_names(client):
    """A great proposal of A-05 that changes A-06 belongs to A-06's line."""
    aid = review_of(client)
    gate_of(client, "AP-1", agent="A-06", decided=APPLIED)
    proposal_of(client, aid, agent="A-06", kind="role_text", section="great", item=0, approval_id="AP-1")
    window_of(client, agent="A-06", prefix="U", verdicts=["approve"] * 5)
    assert line(client, aid) == [entry(agent="A-06", kind="role_text")]


# --- the number after the change --------------------------------------------


def test_four_tasks_since_the_change_say_too_early(client):
    aid = review_of(client)
    gate_of(client, "AP-1", decided=APPLIED)
    proposal_of(client, aid, kind="agent_text", approval_id="AP-1")
    window_of(client, n=4, verdicts=["approve"] * 4)
    assert line(client, aid) == [entry(kind="agent_text", after=None, early=True)]


def test_a_task_started_before_the_change_makes_it_too_early(client):
    """The task that started before the change is not in the window: four tasks left are too few for a number."""
    aid = review_of(client)
    proposal_of(client, aid, kind="model", applied_at=at(APPLIED))
    window_of(client, n=4, verdicts=["approve"] * 4)
    done(client, "T-old", "A-05", 500)
    run(client, "A-05.old", "A-05", 50, 110, "T-old")
    assert line(client, aid) == [entry(after=None, early=True)]


def test_a_task_started_after_the_review_ended_does_not_count(client):
    """The review ended a day after the clock's start: a task whose first build run began after that fills no window."""
    aid = review_of(client)
    proposal_of(client, aid, kind="model", applied_at=at(APPLIED))
    window_of(client, n=4, verdicts=["approve"] * 4)
    done(client, "T-late", "A-05", DAY + 100)
    run(client, "A-05.late", "A-05", DAY + 100, DAY + 160, "T-late")
    assert line(client, aid) == [entry(after=None, early=True)]


def test_a_task_still_building_fills_no_window(client):
    """The window reads done tasks: the fifth, still building at the read, is not one of the five."""
    aid = review_of(client)
    proposal_of(client, aid, kind="model", applied_at=at(APPLIED))
    window_of(client, verdicts=["approve"] * 5)
    client.db.execute("UPDATE task SET status = 'building' WHERE project_id = 'demo' AND id = 'T-1'")
    client.db.commit()
    assert line(client, aid) == [entry(after=None, early=True)]


def test_a_plan_run_before_the_change_does_not_hide_the_task(client):
    """The window reads build runs: a plan run before the change does not push its task out of the window."""
    aid = review_of(client)
    proposal_of(client, aid, kind="model", applied_at=at(APPLIED))
    tids = window_of(client, verdicts=["approve"] * 5)
    for i, tid in enumerate(tids):
        add(client, "run", project_id="demo", id=f"A-05.p{i}", uid=f"A-05.p{i}", agent_id="A-05", task_id=tid,
            mode="plan", status="finished", exit_reason="completed", started_at=at(50), ended_at=at(60),
            created_at=at(50))
    assert line(client, aid) == [entry(after=1.0)]


def test_a_task_done_reopened_and_done_again_counts_once(client):
    """Four tasks with a second build run on one of them are still four: the reopened task counts once."""
    aid = review_of(client)
    proposal_of(client, aid, kind="model", applied_at=at(APPLIED))
    window_of(client, n=4, verdicts=["approve"] * 4)
    client.db.execute("UPDATE task SET status = 'building' WHERE project_id = 'demo' AND id = 'T-4'")
    run(client, "A-05.rerun", "A-05", START + 100, START + 160, "T-4")
    client.db.execute("UPDATE task SET status = 'done' WHERE project_id = 'demo' AND id = 'T-4'")
    client.db.commit()
    assert line(client, aid) == [entry(after=None, early=True)]


def test_a_missing_figure_before_the_change_says_na(client):
    aid = review_of(client)
    proposal_of(client, aid, kind="model", applied_at=at(APPLIED), value=None)
    window_of(client, verdicts=["approve"] * 5)
    assert line(client, aid) == [entry(before=None)]


@pytest.mark.parametrize("target", ["first_pass", "review_rounds"], ids=["first pass", "review rounds"])
def test_unreviewed_tasks_give_no_number(client, target):
    aid = review_of(client)
    proposal_of(client, aid, kind="model", applied_at=at(APPLIED), target=target)
    window_of(client)  # no review rows on the tasks
    assert line(client, aid) == [entry(target=target, after=None)]


def test_no_review_rows_at_all_gives_no_number(client):
    """Tasks of the agent with no run: the window is empty, so the number is 'too early'."""
    aid = review_of(client)
    proposal_of(client, aid, kind="model", applied_at=at(APPLIED))
    assert line(client, aid) == [entry(after=None, early=True)]


def test_review_rounds_counts_every_review_of_the_window(client):
    aid = review_of(client)
    proposal_of(client, aid, kind="model", applied_at=at(APPLIED), target="review_rounds")
    tids = window_of(client, verdicts=["approve"] * 5)
    review(client, "rv-extra", tids[0], "changes", START + 31)  # a second round on one task
    assert line(client, aid) == [entry(target="review_rounds", after=1.2)]


@pytest.mark.parametrize("outcomes", [None, ["skipped"], ["pass", "fail"], ["fail", "error"]],
                         ids=["no runs", "only skipped", "one fail", "all failed"])
def test_the_test_number_is_never_zero_without_tests(client, outcomes):
    aid = review_of(client)
    proposal_of(client, aid, kind="model", applied_at=at(APPLIED), target="test_fail_rate")
    tids = window_of(client)
    if outcomes:
        for i, outcome in enumerate(outcomes):
            check(client, f"tr-{i}", tids[i], outcome, START + 40)
    after = None
    if outcomes in (["pass", "fail"],):
        after = 0.5
    elif outcomes in (["fail", "error"],):
        after = 1.0
    assert line(client, aid) == [entry(target="test_fail_rate", after=after)]


def test_a_stuck_gate_counts_but_questions_do_not(client):
    aid = review_of(client)
    proposal_of(client, aid, kind="model", applied_at=at(APPLIED), target="stuck", value=2)
    tids = window_of(client)
    stuck_of(client, "AP-1", "A-05", tids[0], START + 30)  # counted
    stuck_of(client, "AP-2", "A-05", tids[1], START + 31, questions=["q"])  # a question: not stuck
    # another task of the agent, before the change: not counted
    done(client, "T-old", "A-05", 500)
    run(client, "A-05.old", "A-05", 50, 110, "T-old")
    stuck_of(client, "AP-3", "A-05", "T-old", 60)
    assert line(client, aid) == [entry(target="stuck", before=2.0, after=1)]


def test_another_agents_stuck_gate_does_not_count(client):
    aid = review_of(client)
    proposal_of(client, aid, kind="model", applied_at=at(APPLIED), target="stuck", value=1)
    tids = window_of(client)
    stuck_of(client, "AP-1", "A-06", tids[0], START + 30)
    assert line(client, aid) == [entry(target="stuck", before=1.0, after=0)]


def test_another_projects_gate_does_not_count(client):
    aid = review_of(client)
    proposal_of(client, aid, kind="model", applied_at=at(APPLIED), target="stuck", value=1)
    window_of(client)
    client.db.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES (?, ?, ?, ?, ?)",
                      ("other", "other", "Other", "/tmp/other", at(0)))
    client.db.commit()
    add(client, "approval", project_id="other", id="AP-1", uid="AP-1", gate="stuck", title="stuck",
        agent_id="A-05", task_id="T-1", payload="{}", configured_mode="human", mode="human", created_at=at(0))
    assert line(client, aid) == [entry(target="stuck", before=1.0, after=0)]


def test_another_projects_agents_and_tasks_do_not_count(client):
    """The other project lists the same agent id and has done tasks after the change; they fill no window here."""
    aid = review_of(client)
    proposal_of(client, aid, kind="model", applied_at=at(APPLIED))
    window_of(client, n=4, verdicts=["approve"] * 4)
    client.db.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES (?, ?, ?, ?, ?)",
                      ("other", "other", "Other", "/tmp/other", at(0)))
    add(client, "agent", project_id="other", id="A-05", uid="oa-05", role_id="backend-dev", stage_name="Garage Gus",
        def_status="active", created_by="kit", created_at=at(0))
    for i in range(5):
        tid = f"X-{i + 1}"
        add(client, "task", project_id="other", id=tid, uid=f"x-task-{tid}", phase_id="build", title=tid, status="done",
            agent_id="A-05", branch=tid, created_by="t", created_at=at(0))
        add(client, "run", project_id="other", id=f"oa-05.{i}", uid=f"oa-05.{i}", agent_id="A-05", task_id=tid,
            mode="build", status="finished", exit_reason="completed", started_at=at(START + i),
            ended_at=at(START + i + 60), created_at=at(START + i))
    assert line(client, aid) == [entry(after=None, early=True)]  # four demo tasks: the other five do not make five


def test_no_review_rows_still_gives_the_stuck_number(client):
    """Stuck counts over the window's tasks, reviews or not."""
    aid = review_of(client)
    proposal_of(client, aid, kind="model", applied_at=at(APPLIED), target="stuck", value=0)
    tids = window_of(client)
    stuck_of(client, "AP-1", "A-05", tids[0], START + 30)
    assert line(client, aid) == [entry(target="stuck", before=0.0, after=1)]


# --- when a line is answered -------------------------------------------------


@pytest.mark.parametrize("state", ["running", "failed", "too_few"], ids=["running", "failed", "too few"])
def test_only_a_done_review_answers_a_line(client, state):
    aid = review_of(client, state=state)
    proposal_of(client, aid, kind="model", applied_at=at(APPLIED))
    window_of(client)
    assert line(client, aid) is None


def test_a_done_review_without_changes_gives_an_empty_list(client):
    aid = review_of(client)
    assert line(client, aid) == []


def test_the_line_survives_a_second_read(client):
    aid = review_of(client)
    proposal_of(client, aid, kind="model", applied_at=at(APPLIED))
    window_of(client, verdicts=["approve"] * 5)
    assert line(client, aid) == line(client, aid) == [entry()]