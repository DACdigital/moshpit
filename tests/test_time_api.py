"""Time statistics of a project: sums by crew, agent and task."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from moshpit import db, run_time_store, time_api
from moshpit.api import create_app

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def at(s):
    return (T0 + timedelta(seconds=s)).isoformat()


@pytest.fixture
def client(tmp_path, repo):
    from moshpit.sync import sync_project
    from moshpit.template import write_template

    path = tmp_path / "db" / "time.db"
    with TestClient(create_app(path)) as c:
        write_template(repo, "Demo", "demo")
        c.db = db.connect(path)
        sync_project(c.db, repo)
        yield c
        c.db.close()


def add(c, table, **kw):
    kw = {"project_id": "demo", **kw}
    c.db.execute(f"INSERT INTO {table} ({', '.join(kw)}) VALUES ({', '.join('?' * len(kw))})", list(kw.values()))
    c.db.commit()


def run(c, rid, agent, start, end, task=None, mode="build"):
    add(c, "run", id=rid, uid=rid, agent_id=agent, task_id=task, mode=mode,
        status="running" if end is None else "finished", exit_reason=None if end is None else "completed",
        started_at=at(start), ended_at=None if end is None else at(end), created_at=at(start))


def task(c, tid, status="done"):
    add(c, "task", id=tid, uid=tid, phase_id="build", title=tid, status=status, branch=tid, created_by="t",
        created_at=at(0))


def get(c):
    body = c.get("/v1/projects/demo/time").json()
    return body, {a["agent_id"]: a for a in body["agents"]}, {t["task_id"]: t for t in body["tasks"]}


def test_a_task_lists_both_builder_runs_and_the_review(client):
    task(client, "T-1")
    run(client, "A-05.1", "A-05", 0, 100, "T-1")
    add(client, "review", uid="v1", task_id="T-1", run_id=None, verdict="changes", created_at=at(150))
    run(client, "A-07.1", "A-07", 100, 150, "T-1", "plan")
    run(client, "A-05.2", "A-05", 200, 260, "T-1")
    body, agents, tasks = get(client)
    assert tasks["T-1"]["runs"] == ["A-05.1", "A-07.1", "A-05.2"]
    assert tasks["T-1"]["run_seconds"] == tasks["T-1"]["agent_seconds"] == 210
    assert agents["A-05"]["by_work"] == {"first_build": 100, "fixes": 60}
    assert agents["A-07"]["by_work"] == {"review": 50}
    assert body["crew"]["run_seconds"] == 210 == sum(a["run_seconds"] for a in body["agents"])
    assert body["crew"]["kinds"] == {"thinking": 210}


def test_a_run_nobody_stored_counts_and_the_page_read_stores_nothing(client):
    task(client, "T-1", "building")
    run(client, "A-05.1", "A-05", 0, 100, "T-1")
    body, agents, _ = get(client)
    assert agents["A-05"]["run_seconds"] == body["crew"]["run_seconds"] == 100
    assert not client.db.execute("SELECT 1 FROM run_time").fetchone()


def test_the_server_start_stores_the_runs_from_before(client):
    task(client, "T-1", "building")
    run(client, "A-05.1", "A-05", 0, 100, "T-1")
    with TestClient(create_app(client.db.execute("PRAGMA database_list").fetchone()["file"])):
        pass  # leaving waits for the start's work
    assert [(r["ended"] - r["started"], r["run_id"]) for r in client.db.execute("SELECT * FROM run_time")] == [
        (100, "A-05.1")]


def test_an_error_while_storing_old_runs_is_logged_and_the_server_still_stops(tmp_path, caplog):
    stopped = []
    app = FastAPI()  # only the statistics: other parts of the server need the database to start
    app.state.db_path = tmp_path  # a folder: the start's work cannot open it
    time_api.install(app)

    async def later():
        stopped.append(True)

    app.router.on_shutdown.append(later)
    with TestClient(app):
        pass
    assert stopped == [True]
    assert "the run times were not stored" in caplog.text


def test_stopping_the_server_leaves_the_runs_not_yet_stored_for_the_next_start(client):
    conn = client.db
    for n in range(1, 4):
        run(client, f"A-0{n}.1", f"A-0{n}", 0, 100)
    asked = []
    run_time_store.fill_missing(conn, "demo", stop=lambda: asked.append(True) or len(asked) > 1)
    assert [r["run_id"] for r in conn.execute("SELECT run_id FROM run_time")] == ["A-01.1"]


def test_a_handoff_overlap_counts_once(client):
    task(client, "T-1", "building")
    run(client, "A-05.1", "A-05", 0, 300, "T-1")
    run(client, "A-05.2", "A-05", 240, 600, "T-1")
    body, agents, tasks = get(client)
    assert agents["A-05"]["run_seconds"] == tasks["T-1"]["run_seconds"] == body["crew"]["run_seconds"] == 600


def test_median_task_time_is_agent_hours_of_done_tasks_with_its_count(client):
    for tid, start, seconds, status in (("T-1", 0, 100, "done"), ("T-2", 1000, 300, "done"),
                                        ("T-3", 2000, 900, "building")):
        task(client, tid, status)
        run(client, f"A-05.{tid}", "A-05", start, start + seconds, tid)
    run(client, "A-04.1", "A-04", 0, 50, mode="plan")
    body, agents, _ = get(client)
    assert (agents["A-05"]["tasks_done"], agents["A-05"]["median_task_seconds"]) == (2, 200)
    assert (agents["A-04"]["tasks_done"], agents["A-04"]["median_task_seconds"]) == (0, None)
    assert (body["crew"]["tasks_done"], body["crew"]["median_task_seconds"]) == (2, 200)
    assert agents["A-04"]["by_work"] == {"planning": 50}


def test_a_run_without_a_task_or_not_a_build_is_other_work(client):
    task(client, "T-1", "building")
    run(client, "A-05.1", "A-05", 0, 30)
    run(client, "A-05.2", "A-05", 100, 120, "T-1", "plan")
    _, agents, _ = get(client)
    assert agents["A-05"]["by_work"] == {"other": 50}


def test_a_running_run_is_counted_apart(client):
    run(client, "A-05.1", "A-05", 0, None)
    body, agents, _ = get(client)
    assert (body["running"], body["agents"], body["crew"]["run_seconds"]) == (1, [], 0)


def test_an_unknown_project_is_refused(client):
    r = client.get("/v1/projects/nope/time")
    assert r.status_code == 404 and r.json()["error"]["code"] == "PROJECT_NOT_FOUND"  # our refusal, not a missing route


def recent(c, rid, agent, hours_ago, seconds, model=None, task_id=None):
    start = datetime.now(UTC) - timedelta(hours=hours_ago)
    add(c, "run", id=rid, uid=rid, agent_id=agent, task_id=task_id, mode="build", status="finished", model=model,
        exit_reason="completed", started_at=start.isoformat(), ended_at=(start + timedelta(seconds=seconds)).isoformat(),
        created_at=start.isoformat())


def test_a_period_cuts_runs_at_its_edges_and_compares_with_the_period_before(client):
    recent(client, "A-05.1", "A-05", 36, 100)  # the day before
    recent(client, "A-05.2", "A-05", 25, 7200)  # one hour on each side of the edge
    recent(client, "A-05.3", "A-05", 2, 50)
    body = client.get("/v1/projects/demo/time?period=24h").json()
    assert body["crew"]["run_seconds"] == pytest.approx(3650, abs=5)
    assert body["previous"]["crew"]["run_seconds"] == pytest.approx(3700, abs=5)
    assert client.get("/v1/projects/demo/time").json()["previous"] is None


def test_a_done_task_belongs_to_the_period_in_which_it_was_done(client):
    for tid, hours in (("T-1", 2), ("T-2", 36)):
        task(client, tid)
        recent(client, f"A-05.{tid}", "A-05", hours + 1, 100, task_id=tid)
        add(client, "audit_event", uid=tid, ts=(datetime.now(UTC) - timedelta(hours=hours)).isoformat(),
            actor_type="human", actor_id="h", action="changed task status", object_type="task", object_id=tid,
            detail='{"to": "done"}', created_at="t")
    body = client.get("/v1/projects/demo/time?period=24h").json()
    assert (body["crew"]["tasks_done"], body["previous"]["crew"]["tasks_done"]) == (1, 1)
    assert client.get("/v1/projects/demo/time").json()["crew"]["tasks_done"] == 2


def test_role_and_model_filters_apply_to_every_figure(client):
    recent(client, "A-05.1", "A-05", 3, 100)
    recent(client, "A-05.2", "A-05", 2, 40, "local:box/qwen")
    recent(client, "A-07.1", "A-07", 1, 10)
    def total(query):
        return client.get(f"/v1/projects/demo/time?{query}").json()["crew"]["run_seconds"]

    assert (total(""), total("model=local"), total("model=claude"), total("role=reviewer")) == (150, 40, 110, 10)
    body = client.get("/v1/projects/demo/time?role=reviewer").json()
    assert [a["agent_id"] for a in body["agents"]] == ["A-07"] and body["agents"][0]["role_id"] == "reviewer"
    assert "reviewer" in body["roles"] and len(body["roles"]) == 2
    assert client.get("/v1/projects/demo/time?period=2h").status_code == 422


def test_an_agent_has_its_review_rounds_first_approvals_and_tokens(client):
    for tid, verdicts in (("T-1", ("approve",)), ("T-2", ("changes", "changes", "approve"))):
        task(client, tid)
        run(client, f"A-05.{tid}", "A-05", 0 if tid == "T-1" else 10, 10 if tid == "T-1" else 20, tid)
        for n, verdict in enumerate(verdicts):
            add(client, "review", uid=f"{tid}-{n}", task_id=tid, verdict=verdict, created_at=at(20 + n))
    add(client, "usage_record", uid="u", run_id="A-05.T-1", ts=at(5), model="m", tokens_in=100, tokens_out=20,
        created_at=at(5))
    client.db.execute("UPDATE run SET tokens_in = 7, tokens_out = 3 WHERE id = 'A-05.T-2'")
    client.db.commit()
    run(client, "A-07.1", "A-07", 0, 10, "T-1", "plan")
    _, agents, _ = get(client)
    mine = agents["A-05"]
    assert (mine["reviewed_tasks"], mine["review_rounds"], mine["first_pass"]) == (2, 2, 0.5)
    assert (mine["tokens_in"], mine["tokens_out"]) == (107, 23)
    theirs = agents["A-07"]  # a reviewer builds nothing, and nothing recorded its tokens
    assert (theirs["reviewed_tasks"], theirs["review_rounds"], theirs["first_pass"], theirs["tokens_in"]) == (0, None, None, None)


def test_a_done_task_is_in_the_row_of_every_agent_who_worked_on_it_also_before_the_period(client):
    task(client, "T-1")
    recent(client, "A-07.1", "A-07", 30, 600, task_id="T-1")  # before the period
    recent(client, "A-05.1", "A-05", 2, 100, task_id="T-1")
    add(client, "audit_event", uid="e", ts=(datetime.now(UTC) - timedelta(hours=1)).isoformat(), actor_type="human",
        actor_id="h", action="changed task status", object_type="task", object_id="T-1", detail='{"to": "done"}',
        created_at="t")
    body = client.get("/v1/projects/demo/time?period=24h").json()
    agents = {a["agent_id"]: a for a in body["agents"]}
    assert (body["crew"]["tasks_done"], body["crew"]["median_task_seconds"]) == (1, 700)  # the task once
    assert [(agents[a]["tasks_done"], agents[a]["median_task_seconds"]) for a in ("A-05", "A-07")] == [(1, 100), (1, 600)]
    # hours are those of the period, and each belongs to one agent
    assert (agents["A-05"]["run_seconds"], agents["A-07"]["run_seconds"], body["crew"]["run_seconds"]) == (100, 0, 100)
    assert agents["A-07"]["name"]  # a row like any other


def segments(c, rid, *parts):
    at_second = int(T0.timestamp())
    for seconds, kind in parts:
        add(c, "run_time", run_id=rid, started=at_second, ended=at_second + seconds, kind=kind)
        at_second += seconds


def test_agent_time_leaves_out_waiting_and_idle_time_of_agents_at_work_together(client):
    for tid, agent, rid in (("T-1", "A-05", "A-05.1"), ("T-2", "A-07", "A-07.1")):
        task(client, tid)
        run(client, rid, agent, 0, 100, tid)
    segments(client, "A-05.1", (40, "thinking"), (50, "wait_person"), (10, "idle"))
    segments(client, "A-07.1", (30, "tests"), (60, "wait_agent"), (10, "unknown"))
    body, agents, tasks = get(client)
    assert (agents["A-05"]["agent_seconds"], agents["A-05"]["run_seconds"]) == (40, 100)
    assert (agents["A-07"]["agent_seconds"], agents["A-07"]["run_seconds"]) == (30, 100)
    assert (body["crew"]["agent_seconds"], body["crew"]["run_seconds"]) == (70, 200)
    assert (tasks["T-1"]["agent_seconds"], tasks["T-1"]["run_seconds"]) == (40, 100)
    assert agents["A-05"]["by_work"] == {"first_build": 40}
    assert agents["A-07"]["by_work"] == {"review": 30}
    assert body["crew"]["by_work"] == {"first_build": 40, "review": 30}
    assert [agents[a]["median_task_seconds"] for a in ("A-05", "A-07")] == [40, 30]
    assert body["crew"]["median_task_seconds"] == 35


def test_a_task_marked_done_again_counts_in_the_period_of_the_last_mark(client):
    task(client, "T-1")
    recent(client, "A-05.1", "A-05", 50, 100, task_id="T-1")
    for uid, hours in (("first", 36), ("again", 2)):
        add(client, "audit_event", uid=uid, ts=(datetime.now(UTC) - timedelta(hours=hours)).isoformat(),
            actor_type="human", actor_id="h", action="changed task status", object_type="task", object_id="T-1",
            detail='{"to": "done"}', created_at="t")
    body = client.get("/v1/projects/demo/time?period=24h").json()
    assert (body["crew"]["tasks_done"], body["previous"]["crew"]["tasks_done"]) == (1, 0)


def test_review_figures_and_tokens_are_those_of_the_period(client):
    for tid, hours, spent in (("T-1", 48, 1000), ("T-2", 2, 7)):
        task(client, tid)
        recent(client, f"A-05.{tid}", "A-05", hours, 100, task_id=tid)
        client.db.execute("UPDATE run SET tokens_in = ?, tokens_out = 3 WHERE id = ?", (spent, f"A-05.{tid}"))
        add(client, "review", uid=tid, task_id=tid, verdict="approve" if tid == "T-2" else "changes",
            created_at=(datetime.now(UTC) - timedelta(hours=hours - 1)).isoformat())
    mine = client.get("/v1/projects/demo/time?period=24h").json()["agents"][0]
    assert (mine["reviewed_tasks"], mine["review_rounds"], mine["first_pass"]) == (1, 1, 1)
    assert (mine["tokens_in"], mine["tokens_out"]) == (7, 3)
