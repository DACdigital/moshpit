"""Numbers and evidence of a review of the crew: per agent, per role by task size, this period and the one before."""

import json

import pytest

from moshpit import appraisal_numbers, run_time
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
        "stuck": 1, "tokens_in": 7, "tokens_out": 3}
    assert sorted(out["now"]["agents"]) == ["A-05", "A-07"]  # agents with nothing in the period are left out
    assert out["before"] == {
        "agents": {"A-05": {
            "role_id": role, "tasks_done": 1, "median_task_seconds": 40, "reviewed_tasks": 1, "review_rounds": 1,
            "first_pass": 1, "test_runs": 0, "test_fail_rate": None, "stuck": 1, "tokens_in": 100, "tokens_out": 1}},
        "roles": {role: {"1": None, "2-3": None, "4+": None}}}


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
