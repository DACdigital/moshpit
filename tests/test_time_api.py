"""Time statistics of a project: sums by crew, agent and task."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from moshpit import db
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
    assert client.get("/v1/projects/nope/time").status_code == 404
