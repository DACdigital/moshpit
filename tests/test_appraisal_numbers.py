"""Numbers and evidence of a review of the crew: per agent, per role by task size, this period and the one before."""

import json

import pytest

from moshpit import appraisal_numbers, appraisal_store, run_time
from tests.test_time_api import add, at, client, run, task  # noqa: F401  (client is a fixture)

T = run_time.seconds(at(0))
DAY = 86400


def done(c, tid, agent, when, owns=("a.py",)):
    """A task of `agent`, marked done `when` seconds after the start."""
    task(c, tid)
    c.db.execute("UPDATE task SET agent_id = ?, owns = ? WHERE id = ?",
                 (agent, json.dumps(list(owns)), tid))
    add(c, "audit_event", uid=f"done-{tid}", ts=at(when), actor_type="moshpit", actor_id="moshpit",
        action="changed task status", object_type="task", object_id=tid, detail='{"to": "done"}', created_at=at(when))


def review(c, uid, tid, verdict, when, findings=(), summary="", run_id=None):
    add(c, "review", uid=uid, task_id=tid, run_id=run_id, verdict=verdict, summary=summary,
        findings=json.dumps(list(findings)), created_at=at(when))


def check(c, uid, tid, outcome, when):
    add(c, "test_result", uid=uid, task_id=tid, kind="tests", command="pytest -q", outcome=outcome, ran_at=at(when))


def stuck(c, aid, agent, when, **payload):
    add(c, "approval", id=aid, uid=aid, gate="stuck", title=f"stuck {aid}", agent_id=agent, payload=json.dumps(payload),
        configured_mode="human", mode="human", created_at=at(when))


def numbers(c, since=DAY, until=2 * DAY):
    return appraisal_numbers.numbers(c.db, "demo", None if since is None else T + since, T + until)


def test_an_agents_figures_are_those_of_the_period_and_the_period_before_stands_beside_them(client):  # noqa: F811
    done(client, "T-1", "A-05", 100)  # the period before
    review(client, "v1", "T-1", "approve", 90)
    done(client, "T-2", "A-05", DAY + 500)
    review(client, "v2", "T-2", "changes", DAY + 100)
    review(client, "v3", "T-2", "approve", DAY + 400)
    done(client, "T-6", "A-05", DAY + 600)  # no recorded time: not a task of 0 seconds
    run(client, "A-05.0", "A-05", 10, 50, "T-1")  # the period before
    run(client, "A-05.1", "A-05", DAY, DAY + 60, "T-2")
    for kind, start, end in (("thinking", DAY, DAY + 40), ("wait_person", DAY + 40, DAY + 60)):  # waiting is not work
        add(client, "run_time", run_id="A-05.1", started=T + start, ended=T + end, kind=kind)
    run(client, "A-07.1", "A-07", DAY + 70, DAY + 900, "T-2", "plan")
    add(client, "usage_record", uid="u0", run_id="A-05.0", ts=at(10), model="m", tokens_in=100, tokens_out=1,
        created_at=at(10))
    add(client, "usage_record", uid="u1", run_id="A-05.1", ts=at(DAY), model="m", tokens_in=7, tokens_out=3,
        created_at=at(DAY))
    check(client, "r1", "T-2", "fail", DAY + 10)
    check(client, "r2", "T-2", "pass", DAY + 20)
    check(client, "r3", "T-2", "skipped", DAY + 30)
    stuck(client, "AP-1", "A-05", DAY + 40)
    stuck(client, "AP-2", "A-05", DAY + 50, question="which one?")
    stuck(client, "AP-3", "A-05", 50)  # the period before
    out = numbers(client)
    role = client.db.execute("SELECT role_id FROM agent WHERE id = 'A-05'").fetchone()["role_id"]
    assert out["now"]["agents"]["A-05"] == {
        "role_id": role, "tasks_done": 2, "median_task_seconds": 40,
        "reviewed_tasks": 1, "review_rounds": 2, "first_pass": 0, "test_runs": 2, "test_fail_rate": 0.5,
        "stuck": 1, "merge_fails": 0, "stopped": 0, "tokens_in": 7, "tokens_out": 3}
    assert sorted(out["now"]["agents"]) == ["A-05", "A-07"]  # agents with nothing in the period are left out
    assert out["before"] == {
        "agents": {"A-05": {
            "role_id": role, "tasks_done": 1, "median_task_seconds": 40, "reviewed_tasks": 1, "review_rounds": 1,
            "first_pass": 1, "test_runs": 0, "test_fail_rate": None, "stuck": 1, "merge_fails": 0, "stopped": 0,
            "tokens_in": 100, "tokens_out": 1}},
        "roles": {role: {"1": None, "2-3": None, "4+": None}},
        "questions": {"to_person": 0, "waited_seconds": 0}}
    assert out["now"]["questions"] == {"to_person": 1, "waited_seconds": 2 * DAY - (DAY + 50)}


def test_the_whole_history_has_no_period_before(client):  # noqa: F811
    done(client, "T-1", "A-05", 100)
    out = numbers(client, since=None)
    assert out["before"] is None and out["now"]["agents"]["A-05"]["tasks_done"] == 1
    assert out["now"]["agents"]["A-05"]["median_task_seconds"] is None  # no recorded time at all


def test_agents_of_a_role_are_compared_per_task_size_only_with_three_tasks_each(client):  # noqa: F811
    client.db.execute("UPDATE agent SET role_id = 'builder' WHERE id IN ('A-05', 'A-06', 'A-07')")
    n = 0
    for agent, sizes in (("A-05", (1, 1, 1, 2, 2, 2, 4)), ("A-06", (1, 1, 1, 3, 3, 5, 0)), ("A-07", (1, 1))):  # 0: size not known
        for paths in sizes:
            n += 1
            done(client, f"T-{n}", agent, DAY + n, owns=[f"{p}.py" for p in range(paths)])
    sizes = numbers(client)["now"]["roles"]["builder"]
    assert sorted(sizes["1"]) == ["A-05", "A-06"]  # two tasks are not enough for A-07
    assert sizes["1"]["A-05"]["tasks_done"] == 3
    assert sizes["2-3"] is None and sizes["4+"] is None  # only one side has three


def test_the_evidence_lists_mistakes_and_good_work_with_ids_and_links(client):  # noqa: F811
    done(client, "T-1", "A-05", DAY + 500)
    review(client, "v1", "T-1", "changes", DAY + 100, run_id="A-07.1", findings=[
        {"severity": "blocking", "file": "a.py", "line": 3, "text": "no check"},
        {"severity": "nit", "file": "a.py", "line": 4, "text": "a name"},
        {"severity": "advisory", "file": "a.py", "line": 5, "text": "maybe"}])
    review(client, "v2", "T-1", "changes", DAY + 200, summary="still no check")
    review(client, "v6", "T-1", "approve", DAY + 450)  # not the first review: no first pass
    check(client, "r1", "T-1", "fail", DAY + 300)
    stuck(client, "AP-1", "A-05", DAY + 400)
    done(client, "T-2", "A-05", DAY + 600)
    review(client, "v3", "T-2", "approve", DAY + 550)
    check(client, "r2", "T-2", "pass", DAY + 560)
    done(client, "T-3", "A-05", 100)  # done and reviewed before the period
    review(client, "v4", "T-3", "approve", 90)
    check(client, "r3", "T-2", "skipped", DAY + 570)
    stuck(client, "AP-2", "A-05", 50)  # before the period
    task(client, "T-4", "building")  # not done: its passing check is not finished work
    client.db.execute("UPDATE task SET agent_id = 'A-05' WHERE id = 'T-4'")
    check(client, "r4", "T-4", "pass", DAY + 580)
    task(client, "T-5")  # no builder: nothing to name
    review(client, "v5", "T-5", "changes", DAY + 590, summary="whose?")
    check(client, "r5", "T-5", "fail", DAY + 595)
    task(client, "T&6", "building")  # an id that must be escaped in a link
    client.db.execute("UPDATE task SET agent_id = 'A-05' WHERE id = 'T&6'")
    check(client, "r6", "T&6", "fail", DAY + 598)
    found = appraisal_numbers.evidence(client.db, "demo", T + DAY, T + 2 * DAY)
    assert [(e["id"], e["good"], e["link"]) for e in found] == [
        ("finding:v1:0", False, "/p/demo/runs/A-07.1"),
        ("finding:v2:0", False, "/p/demo/outcomes?task=T-1"),
        ("test:r1", False, "/p/demo/outcomes?task=T-1"),
        ("stuck:AP-1", False, "/p/demo/approvals"),
        ("first_pass:T-2", True, "/p/demo/outcomes?task=T-2"),
        ("test:r6", False, "/p/demo/outcomes?task=T%266"),
        ("green:T-2", True, "/p/demo/outcomes?task=T-2"),
    ]
    assert {(e["agent_id"], e["task_id"]) for e in found if e["id"] != "stuck:AP-1"} == {
        ("A-05", "T-1"), ("A-05", "T-2"), ("A-05", "T&6")}
    assert found[0]["text"] == "a.py:3: no check" and found[1]["text"] == "still no check"


def test_the_writer_of_reviews_is_not_among_the_reviewed_agents(client):  # noqa: F811
    client.db.execute("UPDATE agent SET role_id = 'appraiser' WHERE id = 'A-07'")
    for rid, agent in (("A-05.1", "A-05"), ("A-07.1", "A-07")):
        run(client, rid, agent, DAY, DAY + 60)
    assert set(numbers(client)["now"]["agents"]) == {"A-05"}
    for tid, agent in (("T-1", "A-05"), ("T-2", "A-07")):  # work from before an agent was given the writer's role
        done(client, tid, agent, DAY + 500)
        review(client, f"v{tid}", tid, "changes", DAY + 100)
    stuck(client, "AP-1", "A-07", DAY + 200)
    found = appraisal_numbers.evidence(client.db, "demo", T + DAY, T + 2 * DAY)
    assert [(e["agent_id"], e["role_id"]) for e in found] == [("A-05", "backend-dev")]


def test_work_of_nobody_in_the_crew_is_no_evidence(client):  # noqa: F811
    done(client, "T-1", "A-05", DAY + 500)
    review(client, "v1", "T-1", "changes", DAY + 100)
    client.db.execute("UPDATE task SET agent_id = 'A-90' WHERE id = 'T-1'")  # removed from the crew: no row is left
    stuck(client, "AP-1", None, DAY + 200)
    assert appraisal_numbers.evidence(client.db, "demo", T + DAY, T + 2 * DAY) == []


@pytest.mark.parametrize("stored", ["not json", "{\"text\": \"x\"}", "[1, \"x\"]", "7"],
                         ids=["no-json", "object", "not-objects", "number"])
def test_a_stored_findings_list_in_a_wrong_form_gives_the_summary(client, stored):  # noqa: F811
    done(client, "T-1", "A-05", DAY + 500)
    add(client, "review", uid="v1", task_id="T-1", run_id=None, verdict="changes", summary="see above",
        findings=stored, created_at=at(DAY + 100))
    found = appraisal_numbers.evidence(client.db, "demo", T + DAY, T + 2 * DAY)
    assert [e["text"] for e in found] == ["see above"]


def moved(c, uid, tid, when, to, note=None):
    add(c, "audit_event", uid=uid, ts=at(when), actor_type="moshpit", actor_id="moshpit", action="changed task status",
        object_type="task", object_id=tid, detail=json.dumps({"to": to, "note": note}), created_at=at(when))


def merge_failed(c, uid, tid, when, reason="acceptance_fail", action="merge check failed"):
    add(c, "audit_event", uid=uid, ts=at(when), actor_type="moshpit", actor_id="moshpit", action=action,
        object_type="task", object_id=tid, detail=json.dumps({"ok": False, "reason": reason}), created_at=at(when))


def asked(c, aid, agent, tid, when, answered=None, gate="stuck", mode="human", by="human", **payload):
    add(c, "approval", id=aid, uid=aid, gate=gate, title=f"which test is right {aid}", agent_id=agent, task_id=tid,
        payload=json.dumps(payload or {"question": "which?"}), configured_mode=mode, mode=mode,
        status="answered" if answered else "open", decider_kind=by if answered else None,
        decided_at=None if answered is None else at(answered), created_at=at(when))


def stops(c):
    found = appraisal_numbers.evidence(c.db, "demo", T + DAY, T + 2 * DAY)
    return {e["id"]: (e["agent_id"], e["task_id"], e["text"]) for e in found if not e["good"]}


def test_the_evidence_holds_both_stops_of_a_run_that_two_things_stopped(client):  # noqa: F811
    # one task parked for a question to a person, one stuck after failed merge checks
    task(client, "T-1")
    done(client, "T-2", "A-07", DAY + 900)
    client.db.execute("UPDATE task SET agent_id = 'A-05' WHERE id = 'T-1'")
    asked(client, "AP-1", "A-05", "T-1", DAY + 100, answered=DAY + 700)
    for n in (1, 2, 3):
        merge_failed(client, f"m{n}", "T-2", DAY + 200 + n)
    moved(client, "s1", "T-2", DAY + 300, "stuck", "the acceptance tests failed 3 times")
    moved(client, "s2", "T-2", DAY + 800, "building")
    check(client, "r1", "T-2", "pass", DAY + 850)
    found = stops(client)
    assert found["question:AP-1"] == ("A-05", "T-1", "question to a person, the project waited 10 min: which test is right AP-1")
    assert found["blocked:s1"] == ("A-07", "T-2", "the task became stuck: the acceptance tests failed 3 times")
    assert [found[f"merge:m{n}"] for n in (1, 2, 3)] == [("A-07", "T-2", "merge check failed: acceptance_fail")] * 3
    assert "blocked:s2" not in found
    entries = appraisal_numbers.evidence(client.db, "demo", T + DAY, T + 2 * DAY)
    assert "green:T-2" not in {e["id"] for e in entries}  # not said of a task whose merge check failed


def test_only_a_question_that_went_to_a_person_is_a_stop(client):  # noqa: F811
    task(client, "T-1")
    client.db.execute("UPDATE task SET agent_id = 'A-05' WHERE id = 'T-1'")
    asked(client, "AP-1", "A-05", "T-1", DAY + 100, gate="question", mode="lead", by="lead", answered=DAY + 160)
    asked(client, "AP-2", "A-05", "T-1", DAY + 100, gate="question", mode="lead", by="human", answered=DAY + 160)
    asked(client, "AP-3", None, "T-1", DAY + 200)  # still waiting; nobody named: the task's builder
    asked(client, "AP-4", "A-05", "T-1", DAY + 300, gate="stuck", note="gave up")  # not a question
    found = stops(client)
    assert sorted(k for k in found if k.startswith("question:")) == ["question:AP-2", "question:AP-3"]
    assert found["question:AP-3"] == ("A-05", "T-1", "question to a person, still waiting: which test is right AP-3")


def test_stops_before_the_period_are_left_out_and_old_merge_failures_still_deny_green(client):  # noqa: F811
    done(client, "T-1", "A-05", DAY + 500)
    merge_failed(client, "m1", "T-1", 100)
    merge_failed(client, "m2", "T-9", DAY + 100)  # a task nobody built: nobody's stop
    asked(client, "AP-2", None, None, DAY + 100)
    moved(client, "s1", "T-1", 100, "stuck", "old")
    asked(client, "AP-1", "A-05", "T-1", 100)
    check(client, "r1", "T-1", "pass", DAY + 400)
    assert appraisal_numbers.evidence(client.db, "demo", T + DAY, T + 2 * DAY) == []


def test_the_numbers_count_the_stops_and_how_long_the_project_waited(client):  # noqa: F811
    task(client, "T-1")
    client.db.execute("UPDATE task SET agent_id = 'A-05' WHERE id = 'T-1'")
    merge_failed(client, "m1", "T-1", DAY + 100)
    merge_failed(client, "m2", "T-1", DAY + 200)
    moved(client, "s1", "T-1", DAY + 300, "stuck", "why")
    merge_failed(client, "m0", "T-1", 100)  # the period before
    asked(client, "AP-1", "A-05", "T-1", DAY + 100, answered=DAY + 700)
    asked(client, "AP-2", "A-05", "T-1", DAY + 1000)  # still open: waits until the end of the period
    out = numbers(client, until=DAY + 1060)
    assert (out["now"]["agents"]["A-05"]["merge_fails"], out["now"]["agents"]["A-05"]["stopped"]) == (2, 1)
    assert out["now"]["questions"] == {"to_person": 2, "waited_seconds": 660}


def test_waits_that_overlap_count_once_and_end_with_the_period(client):  # noqa: F811
    task(client, "T-1")
    client.db.execute("UPDATE task SET agent_id = 'A-05' WHERE id = 'T-1'")
    for n in (1, 2, 3):  # one batch, answered together
        asked(client, f"AP-{n}", "A-05", "T-1", DAY + 100, answered=DAY + 700)
    asked(client, "AP-4", "A-05", "T-1", DAY + 400, answered=DAY + 1000)  # overlaps the batch
    asked(client, "AP-5", "A-05", "T-1", DAY + 2000, answered=DAY + 9000)  # answered after the period
    out = numbers(client, until=DAY + 2600)
    assert out["now"]["questions"] == {"to_person": 5, "waited_seconds": 900 + 600}


def suggestions(c):
    return appraisal_numbers.suggestions(c.db, "demo")


def test_the_line_suggests_a_review_only_at_ten_done_tasks(client):  # noqa: F811
    for n in range(9):
        done(client, f"S-{n}", "A-05", 100 + n)
    assert suggestions(client) == []
    done(client, "S-9", "A-05", 200)
    assert suggestions(client) == [{"agent": "A-05", "count": 10, "since_last": False}]


def test_the_line_counts_since_the_last_review_and_not_all_time(client):  # noqa: F811
    for n in range(4):
        done(client, f"S-{n}", "A-05", 100 + n)  # before the review: not counted
    appraisal_store.add(client.db, "demo", "A-05", "7d", T - 100, T + 100, "done", "kit", {})  # an older review
    appraisal_store.add(client.db, "demo", "A-05", "7d", T, T + 500, "done", "kit", {})  # ends before the next nine
    appraisal_store.add(client.db, "demo", "A-05", "7d", T + 400, T + 5000, "running", "kit", {})  # not finished
    for n in range(9):
        done(client, f"S-{n + 4}", "A-05", 600 + n)
    assert suggestions(client) == []
    done(client, "S-13", "A-05", 700)
    assert suggestions(client) == [{"agent": "A-05", "count": 10, "since_last": True}]


def test_a_done_task_with_no_builder_is_not_anyone_suggestion(client):  # noqa: F811
    for n in range(10):
        done(client, f"S-{n}", "A-05", 100 + n)
    task(client, "S-20")  # done and with no builder: not anyone's to count
    assert suggestions(client) == [{"agent": "A-05", "count": 10, "since_last": False}]


def test_the_line_names_no_one_who_left_the_crew_or_writes_the_reviews(client):  # noqa: F811
    client.db.execute("DELETE FROM agent WHERE id = 'A-06'")  # removed from the project
    client.db.execute("UPDATE agent SET role_id = 'appraiser' WHERE id = 'A-07'")
    for n in range(20):  # both would reach ten tasks: the writer's count must still not become a line
        done(client, f"S-{n}", "A-06" if n < 10 else "A-07", 100 + n)
    assert suggestions(client) == []


def test_a_retired_agent_gets_no_line(client):  # noqa: F811
    client.db.execute("UPDATE agent SET def_status = 'retired' WHERE id = 'A-06'")
    for n in range(20):  # both would reach ten tasks: the retired agent's count must not become a line
        done(client, f"S-{n}", "A-06" if n < 10 else "A-05", 100 + n)
    assert suggestions(client) == [{"agent": "A-05", "count": 10, "since_last": False}]


def test_a_task_done_exactly_at_the_end_of_the_last_review_counts(client):  # noqa: F811
    done(client, "S-0", "A-05", 400)  # before the review: not counted
    appraisal_store.add(client.db, "demo", "A-05", "7d", T - 100, T + 500, "done", "kit", {})
    done(client, "S-1", "A-05", 500)  # exactly at the review's end: counted, the comparison is >=
    for n in range(9):
        done(client, f"S-{n + 2}", "A-05", 600 + n)
    assert suggestions(client) == [{"agent": "A-05", "count": 10, "since_last": True}]


def test_a_finished_review_of_the_whole_crew_is_each_agents_last_review(client):  # noqa: F811
    for n in range(4):
        done(client, f"S-{n}", "A-05", 100 + n)  # before the crew review: not counted
    appraisal_store.add(client.db, "demo", "crew", "7d", T - 100, T + 500, "done", "kit", {})
    appraisal_store.add(client.db, "demo", "crew", "7d", T + 400, T + 5000, "running", "kit", {})  # not finished
    for n in range(9):
        done(client, f"S-{n + 4}", "A-05", 600 + n)
    assert suggestions(client) == []
    done(client, "S-13", "A-05", 700)
    assert suggestions(client) == [{"agent": "A-05", "count": 10, "since_last": True}]


def test_a_question_that_nobody_waits_for_has_no_wait(client):  # noqa: F811
    task(client, "T-1")
    client.db.execute("UPDATE task SET agent_id = 'A-05' WHERE id = 'T-1'")
    asked(client, "AP-1", "A-05", "T-1", DAY + 100, answered=DAY + 700, gate="question", question="q", blocking=False)
    asked(client, "AP-2", "A-05", "T-1", DAY + 100, answered=DAY + 160, gate="question", question="q", blocking=True)
    assert numbers(client)["now"]["questions"] == {"to_person": 2, "waited_seconds": 60}
    assert stops(client)["question:AP-1"][2] == "question to a person: which test is right AP-1"
    assert "waited 1 min" in stops(client)["question:AP-2"][2]


def test_an_escalated_question_that_parks_its_task_is_one_stop(client):  # noqa: F811
    task(client, "T-1")
    client.db.execute("UPDATE task SET agent_id = 'A-05' WHERE id = 'T-1'")
    asked(client, "AP-1", "A-05", "T-1", DAY + 100)
    moved(client, "s1", "T-1", DAY + 200, "stuck", "escalated AP-1")
    asked(client, "AP-2", "A-05", "T-1", 100)  # asked before the period: the move is all this period sees of it
    moved(client, "s2", "T-1", DAY + 300, "stuck", "escalated AP-2")
    assert sorted(stops(client)) == ["blocked:s2", "question:AP-1"]
    assert numbers(client)["now"]["agents"]["A-05"]["stopped"] == 1


def test_a_short_wait_inside_a_long_one_adds_nothing_to_the_ones_after_it(client):  # noqa: F811
    task(client, "T-1")
    client.db.execute("UPDATE task SET agent_id = 'A-05' WHERE id = 'T-1'")
    asked(client, "AP-1", "A-05", "T-1", DAY + 100, answered=DAY + 1000)
    asked(client, "AP-2", "A-05", "T-1", DAY + 200, answered=DAY + 300)
    asked(client, "AP-3", "A-05", "T-1", DAY + 500, answered=DAY + 700)
    assert numbers(client)["now"]["questions"]["waited_seconds"] == 900
