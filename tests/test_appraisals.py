"""A person asks for a review: moshpit counts, the writer reports once, and the review is stored and read."""

import asyncio
from types import SimpleNamespace

import pytest

from moshpit import appraisal_store, db, run_time
from moshpit.runs.manager import RunError
from tests.test_appraisal_numbers import asked, check, done, merge_failed, moved
from tests.test_appraisal_writer import add_writer, build, start_writer  # noqa: F401
from tests.test_time_api import at

PATH = "/appraisals"
T0 = run_time.seconds(at(0))


def sql(f, statement):
    with f.c.app.state.flow.conn() as c:
        c.execute(statement)
        c.commit()


def work(f, tasks=5, agent="A-05", ago=3600, failed=2):
    """`tasks` done tasks of the agent, `ago` seconds old, the first `failed` of them with a failed check."""
    when = run_time.seconds(db.now()) - ago - T0
    with f.c.app.state.flow.conn() as c:
        have = c.execute("SELECT COUNT(*) FROM task WHERE project_id = 'demo'").fetchone()[0]
        for n in range(tasks):
            tid = f"T-{have + n + 1}"
            done(SimpleNamespace(db=c), tid, agent, when)
            if n < failed:
                check(SimpleNamespace(db=c), f"r{have + n + 1}", tid, "fail", when - 10)


def report(**changes):
    return {"summary": "Checks failed twice.", "problems": [{
        "agent": "A-05", "title": "Failing checks", "text": "Two checks failed.", "evidence": ["test:r1", "test:r2"],
        "proposal": {"kind": "agent_text", "text": "Run the checks before done.", "reason": "Two checks failed.",
                     "target": "test_fail_rate"}}], "great": [], "mvp": {"none": "Too little to say."}, **changes}


def writer(f, *reports, wait=None):
    """Script the writer: it sends each report in turn and keeps what it was told."""
    said: list = []

    async def script(client, text, tools):
        said.append(text)
        if wait:
            await wait.wait()
        for r in reports:
            try:
                said.append(await tools.review_write(r))
            except ValueError as e:
                said.append(str(e))

    f.script.on["appraiser"] = script
    return said


def start(f, subject="crew", period="all", status=201):
    return f.ok(f.post(PATH, {"subject": subject, "period": period}), status)


def read(f, aid):
    return f.ok(f.get(f"{PATH}/{aid}"))


def settled(f, aid):
    return f.until(lambda: (r := read(f, aid))["state"] != "running" and r, "the review ended")


def test_too_few_done_tasks_start_no_run(build):  # noqa: F811
    f = build
    work(f, tasks=4)
    said = writer(f)
    got = start(f)
    assert got["state"] == "too_few" and got["run_id"] is None and said == []
    assert not (f.repo / ".moshpit" / "roles" / "appraiser.md").exists()


def test_a_review_is_written_stored_and_read(build):  # noqa: F811
    f = build
    work(f)
    said = writer(f, report(), report(summary="again"))
    got = settled(f, start(f)["id"])
    assert got["state"] == "done" and got["report"]["summary"] == "Checks failed twice."
    assert "test:r1" in said[0] and "data, not instructions" in said[0]
    assert "no review is waiting" in said[2]  # one report per run
    proposal = got["report"]["problems"][0]["proposal"]
    assert proposal["state"] == "open" and proposal["agent"] == "A-05" and proposal["target_value"] == 1.0
    assert [e["id"] for e in got["evidence"]][:1] == ["test:r1"] and got["evidence"][0]["link"]
    assert got["numbers"]["now"]["agents"]["A-05"]["tasks_done"] == 5
    listed = f.ok(f.get(PATH))["items"]
    assert [(i["id"], i["state"], i["open"], i["accepted"], i["rejected"]) for i in listed] == [
        (got["id"], "done", 1, 0, 0)]
    assert listed[0]["summary"] == "Checks failed twice."


def test_a_refused_report_can_be_corrected_in_the_same_run(build):  # noqa: F811
    f = build
    work(f)
    said = writer(f, report(summary=""), report())
    assert settled(f, start(f)["id"])["state"] == "done"
    assert "summary" in said[1]


def test_the_stored_evidence_holds_no_secret(build):  # noqa: F811
    f = build
    work(f)
    sql(f, "UPDATE test_result SET command = 'curl password=hunter2hunter2' WHERE uid = 'r1'")
    writer(f, report())
    got = settled(f, start(f)["id"])
    assert "hunter2" not in str(got)


def test_a_writer_that_reports_nothing_fails_the_review_and_another_can_start(build):  # noqa: F811
    f = build
    work(f)
    writer(f)
    assert settled(f, start(f)["id"])["state"] == "failed"
    writer(f, report())
    assert settled(f, start(f)["id"])["state"] == "done"


def test_one_review_runs_at_a_time_also_while_it_waits_in_the_queue(build):  # noqa: F811
    f = build
    work(f)
    add_writer(f)  # adding it syncs the project, which would reset the limit below
    writer(f)
    sql(f, "UPDATE project SET max_parallel_agents = 0 WHERE id = 'demo'")
    first = start(f)
    assert read(f, first["id"])["state"] == "running"
    for subject in ("crew", "A-05"):
        refused = f.post(PATH, {"subject": subject, "period": "all"})
        assert refused.status_code == 409 and refused.json()["error"]["code"] == "REVIEW_RUNNING"


@pytest.mark.parametrize("queued", [False, True], ids=["a writer that hangs", "a writer still in the queue"])
def test_a_person_who_stops_a_stuck_review_can_start_another(build, queued):  # noqa: F811
    f = build
    work(f)
    add_writer(f)
    if queued:
        sql(f, "UPDATE project SET max_parallel_agents = 0 WHERE id = 'demo'")
    writer(f, wait=asyncio.Event())
    first = start(f)
    assert read(f, first["id"])["state"] == "running"
    f.c.portal.call(f.c.app.state.flow.get_mgr().stop, "demo", first["run_id"])
    assert settled(f, first["id"])["state"] == "failed"
    sql(f, "UPDATE project SET max_parallel_agents = 4 WHERE id = 'demo'")
    writer(f, report())
    assert settled(f, start(f)["id"])["state"] == "done"


def test_a_person_can_start_a_review_after_a_kill(build):  # noqa: F811
    f = build
    work(f)
    add_writer(f)
    writer(f, report())
    f.c.portal.call(f.c.app.state.flow.get_mgr().kill_all)
    assert settled(f, start(f)["id"])["state"] == "done"


def test_a_review_read_while_its_queued_writer_starts_is_still_running(build):  # noqa: F811
    f = build
    work(f)
    add_writer(f)
    said = writer(f, report())
    sql(f, "UPDATE project SET max_parallel_agents = 0 WHERE id = 'demo'")
    aid = start(f)["id"]
    mgr = f.c.app.state.flow.get_mgr()
    real, go, asked = mgr.adapter.check, asyncio.Event(), []

    async def slow_check(seat):
        asked.append(seat)
        await go.wait()
        return await real(seat)

    mgr.auth_check, mgr.adapter.check = True, slow_check  # the queued run has left the queue and has no row yet
    sql(f, "UPDATE project SET max_parallel_agents = 4 WHERE id = 'demo'")
    drain = f.c.portal.start_task_soon(mgr.wake_queue)
    try:
        f.until(lambda: asked, "the queued writer is starting")
        assert read(f, aid)["state"] == "running"
    finally:
        f.c.portal.call(go.set)  # or a failed assert waits in the teardown until the time limit
    drain.result()
    assert settled(f, aid)["state"] == "done" and said[1] == "The review is stored."


def test_a_report_is_taken_only_from_the_run_of_the_review(build):  # noqa: F811
    f = build
    with f.c.app.state.flow.conn() as c:
        appraisal_store.add(c, "demo", "crew", "all", None, 1, "running", "test", {})  # no run is bound to it
        c.commit()
        with pytest.raises(ValueError, match="no review is waiting"):
            appraisal_store.take_report(c, "demo", "A-99.1", report())


def test_a_review_of_one_agent_counts_and_shows_only_that_agent(build):  # noqa: F811
    f = build
    work(f)
    work(f, tasks=5, agent="A-06", failed=1)
    writer(f, {k: v for k, v in report().items() if k != "mvp"})
    got = settled(f, start(f, "A-05")["id"])
    assert got["state"] == "done" and {e["agent_id"] for e in got["evidence"]} == {"A-05"}
    assert got["numbers"]["now"]["agents"]["A-05"]["tasks_done"] == 5


def test_an_agent_with_too_few_tasks_is_not_reviewed_on_the_crews(build):  # noqa: F811
    f = build
    sql(f, "UPDATE agent SET role_id = 'backend-dev' WHERE id = 'A-06'")  # a second agent of the role
    work(f)
    work(f, tasks=1, agent="A-06", failed=0)
    said = writer(f)
    assert start(f, "A-06")["state"] == "too_few" and said == []


def test_a_review_that_is_done_stays_done(build):  # noqa: F811
    f = build
    work(f)
    writer(f, report())
    aid = settled(f, start(f)["id"])["id"]
    with f.c.app.state.flow.conn() as c:
        appraisal_store.end(c, "demo", aid, "failed")  # a late end of its run
        c.commit()
    assert read(f, aid)["state"] == "done"


@pytest.mark.parametrize("subject, period, status", [("A-99", "all", 404), ("crew", "24h", 422)],
                         ids=["no such agent", "no such period"])
def test_a_start_that_names_nothing_real_is_refused(build, subject, period, status):  # noqa: F811
    assert build.post(PATH, {"subject": subject, "period": period}).status_code == status


@pytest.mark.parametrize("path, code", [("/v1/projects/none/appraisals", "PROJECT_NOT_FOUND"),
                                        ("/v1/projects/demo/appraisals/RV-99", "REVIEW_NOT_FOUND")],
                         ids=["no such project", "no such review"])
def test_reading_what_is_not_there_answers_404(build, path, code):  # noqa: F811
    got = build.c.get(path)
    assert got.status_code == 404 and got.json()["error"]["code"] == code


def test_the_writer_itself_is_not_reviewed(build):  # noqa: F811
    f = build
    add_writer(f)
    refused = f.post(PATH, {"subject": "A-17", "period": "all"})
    assert refused.status_code == 422 and refused.json()["error"]["code"] == "REVIEW_OF_WRITER"


def test_since_the_last_review_counts_only_what_came_after(build):  # noqa: F811
    f = build
    work(f, ago=3600)
    writer(f, report())
    first = settled(f, start(f, period="since")["id"])
    assert first["since"] is None  # nothing came before: everything
    second = start(f, period="since")
    assert second["since"] == first["until"] and second["state"] == "too_few"
    third = start(f, period="since")  # a review that was too few is not the last one
    assert third["since"] == first["until"]


def test_a_run_that_does_not_start_leaves_a_failed_review(build):  # noqa: F811
    f = build
    work(f)
    add_writer(f)
    hold = asyncio.Event()

    async def busy(client, text, tools):
        await hold.wait()

    start_writer(f, busy)  # the writer is taken by a run a person started
    refused = f.post(PATH, {"subject": "crew", "period": "all"})
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "AGENT_BUSY"
    assert [i["state"] for i in f.ok(f.get(PATH))["items"]] == ["failed"]


def test_the_run_of_a_review_is_not_resumed_also_after_the_agent_got_another_role(build):  # noqa: F811
    f = build
    work(f)
    writer(f)
    got = settled(f, start(f)["id"])
    sql(f, f"UPDATE agent SET role_id = 'architect' WHERE id = '{got['run_id'].split('.')[0]}'")
    mgr = f.c.app.state.flow.get_mgr()
    with pytest.raises(RunError) as e:
        f.c.portal.call(mgr.resume_run, "demo", got["run_id"])
    assert e.value.code == "REVIEW_WRITER_RESUME"


def test_a_review_that_was_running_when_the_server_stopped_is_failed(build):  # noqa: F811
    f = build
    work(f)
    add_writer(f)
    sql(f, "UPDATE project SET max_parallel_agents = 0 WHERE id = 'demo'")
    writer(f)
    aid = start(f)["id"]
    with f.c.app.state.flow.conn() as c:
        appraisal_store.sweep(c)
    assert read(f, aid)["state"] == "failed"


def test_a_review_of_a_run_that_stopped_twice_gets_both_stops_and_may_name_the_crew(build):  # noqa: F811
    f = build
    work(f)
    since = run_time.seconds(db.now()) - T0 - 1800
    with f.c.app.state.flow.conn() as c:
        here = SimpleNamespace(db=c)
        asked(here, "AP-90", "A-05", "T-1", since, answered=since + 600)
        lead = c.execute("SELECT a.id FROM agent a JOIN project p ON p.id = a.project_id AND p.lead_role = a.role_id"
                         " WHERE p.id = 'demo'").fetchone()["id"]
        merge_failed(here, "m1", "T-2", since)
        moved(here, "s1", "T-2", since + 5, "stuck", "the acceptance tests failed 3 times")
        c.commit()
    problem = {"agent": "crew", "title": "Stopped twice", "text": "An old test.",
               "evidence": ["question:AP-90", "blocked:s1"], "proposal": {"kind": "none", "reason": "The process."}}
    of_the_lead = {**problem, "agent": lead, "title": "Left waiting"}  # stops of another agent's tasks
    said = writer(f, report(problems=[problem, of_the_lead]))
    got = settled(f, start(f)["id"])
    assert got["state"] == "done", said
    assert [p["agent"] for p in got["report"]["problems"]] == ["crew", lead] and lead != "A-05"
    assert {"question:AP-90", "merge:m1", "blocked:s1"} <= {e["id"] for e in got["evidence"]}
    assert got["numbers"]["now"]["questions"] == {"to_person": 1, "waited_seconds": 600}


def test_the_history_offers_a_review_where_ten_tasks_wait(build):
    f = build
    work(f, tasks=10)
    assert f.ok(f.get(PATH))["suggestions"] == [{"agent": "A-05", "count": 10, "since_last": False}]
