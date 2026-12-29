import json

import pytest
from fastapi.testclient import TestClient

from moshpit import db
from moshpit.api import create_app

T0 = "2026-01-05T"


@pytest.fixture
def client(tmp_path):
    app = create_app(tmp_path / "db" / "cmp.db")
    with TestClient(app) as c:
        c.db_path = tmp_path / "db" / "cmp.db"
        yield c


def _seed(path, pid="demo"):
    """backend-dev has A-05 (from the template), A-90 and A-91 (no runs at all)."""
    c = db.connect(path)
    now = db.now()

    def ins(table, **kw):
        kw = {"project_id": pid, **kw}
        c.execute(f"INSERT INTO {table} ({', '.join(kw)}) VALUES ({', '.join('?' * len(kw))})", list(kw.values()))

    for aid, name in (("A-90", "Vex Harlow"), ("A-91", "Quiet Ned")):
        ins("agent", id=aid, uid=db.new_uid(), role_id="backend-dev", stage_name=name, def_status="active",
            created_by="test", avatar=json.dumps({"seed": 7}), created_at=now)

    def run(rid, agent, start, end):
        ins("run", id=rid, uid=db.new_uid(), agent_id=agent, mode="build", status="finished" if end else "running",
            started_at=T0 + start, ended_at=(T0 + end) if end else None, created_at=now)

    def usage(rid, micro):
        ins("usage_record", uid=db.new_uid(), run_id=rid, ts=now, model="m", cost_estimate_usd_micro=micro, created_at=now)

    def task(tid, agent, status):
        ins("task", id=tid, uid=db.new_uid(), phase_id="build", title=tid, status=status, agent_id=agent,
            branch=f"task/{tid}", created_by="test", created_at=now)

    def review(tid, verdict, at):
        ins("review", uid=db.new_uid(), task_id=tid, verdict=verdict, created_at=T0 + at)

    def test(tid, outcome):
        ins("test_result", uid=db.new_uid(), task_id=tid, kind="tests", command="pytest", outcome=outcome, ran_at=now)

    def stuck(agent, payload):
        ins("approval", id=f"AP-{db.new_uid()[-6:]}", uid=db.new_uid(), gate="stuck", title="stuck", agent_id=agent,
            payload=json.dumps(payload), configured_mode="human", mode="human", created_at=now)

    # A-05: runs of 30 and 10 minutes plus one still running; $2.00 in total
    run("R-1", "A-05", "10:00:00", "10:30:00")
    run("R-2", "A-05", "11:00:00", "11:10:00")
    run("R-3", "A-05", "12:00:00", None)
    usage("R-1", 1_500_000)
    usage("R-2", 500_000)
    task("T-1", "A-05", "done")
    task("T-2", "A-05", "done")
    task("T-3", "A-05", "building")
    task("T-9", "A-05", "cancelled")
    review("T-1", "approve", "10:40:00")  # inserted first, but the changes review is older
    review("T-1", "changes", "10:35:00")
    review("T-2", "approve", "11:20:00")
    test("T-1", "fail")
    test("T-1", "pass")
    test("T-2", "pass")
    test("T-3", "skipped")
    stuck("A-05", {"reason": "ended without done"})
    stuck("A-05", {"questions": [{"text": "which db?"}]})  # a question is not stuck
    stuck("A-05", {"question": "which db?", "options": [], "recommendation": None})  # nor is moshpit_ask

    # A-90: one 60 minute run, $3.00, one task approved at first look, tests pass and error
    run("R-4", "A-90", "09:00:00", "10:00:00")
    usage("R-4", 3_000_000)
    task("T-4", "A-90", "done")
    review("T-4", "approve", "10:10:00")
    test("T-4", "pass")
    test("T-4", "error")
    c.commit()
    c.close()


@pytest.fixture
def seeded(client, repo):
    assert client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}).status_code == 201
    _seed(client.db_path)
    return client


def by_id(body):
    return {r["agent"]["id"]: r for r in body["agents"]}


def test_compare_numbers(seeded):
    r = seeded.get("/v1/projects/demo/compare?role=backend-dev")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["role"] == "backend-dev"
    assert [r["agent"]["id"] for r in body["agents"]] == ["A-05", "A-90", "A-91"]
    rows = by_id(body)

    a = rows["A-05"]
    assert a["agent"]["stage_name"] and "avatar" in a["agent"]
    assert (a["runs"], a["tasks_done"], a["tasks_open"]) == (3, 2, 1)
    assert a["first_pass"] == 0.5
    assert a["test_fail_rate"] == pytest.approx(1 / 3)
    assert a["stuck"] == 1
    assert a["cost_usd"] == pytest.approx(2.0)
    assert a["cost_per_done_usd"] == pytest.approx(1.0)
    assert a["median_run_min"] == pytest.approx(20.0)

    b = rows["A-90"]
    assert b["agent"] == {"id": "A-90", "stage_name": "Vex Harlow", "avatar": {"seed": 7}}
    assert (b["runs"], b["tasks_done"], b["tasks_open"]) == (1, 1, 0)
    assert b["first_pass"] == 1.0
    assert b["test_fail_rate"] == 0.5
    assert b["stuck"] == 0
    assert b["cost_usd"] == pytest.approx(3.0) and b["cost_per_done_usd"] == pytest.approx(3.0)
    assert b["median_run_min"] == pytest.approx(60.0)


def test_agent_without_runs_has_nulls(seeded):
    n = by_id(seeded.get("/v1/projects/demo/compare?role=backend-dev").json())["A-91"]
    assert (n["runs"], n["tasks_done"], n["tasks_open"], n["stuck"], n["cost_usd"]) == (0, 0, 0, 0, 0)
    assert n["first_pass"] is None and n["test_fail_rate"] is None
    assert n["cost_per_done_usd"] is None and n["median_run_min"] is None


def test_default_role_and_picker(seeded):
    body = seeded.get("/v1/projects/demo/compare").json()
    assert body["role"] == "backend-dev"
    assert body["roles"] == ["backend-dev"]
    assert len(body["agents"]) == 3


def test_single_agent_role(seeded):
    body = seeded.get("/v1/projects/demo/compare?role=qa").json()
    assert body["role"] == "qa" and len(body["agents"]) == 1


def test_unknown_role_and_project(seeded):
    r = seeded.get("/v1/projects/demo/compare?role=nope")
    assert r.status_code == 404 and r.json()["error"]["code"] == "ROLE_NOT_FOUND"
    assert seeded.get("/v1/projects/zzz/compare").status_code == 404


def test_median_run_time_leaves_out_time_in_which_the_server_did_not_run(seeded):
    url = "/v1/projects/demo/compare?role=backend-dev"
    median = by_id(seeded.get(url).json())["A-05"]["median_run_min"]
    assert median > 0
    c = db.connect(seeded.db_path)
    c.execute("INSERT INTO server_gap (started, ended) VALUES ('2025-01-01T00:00:00+00:00', '2025-01-02T00:00:00+00:00')")
    c.commit()
    assert by_id(seeded.get(url).json())["A-05"]["median_run_min"] == median  # a gap that touches no run
    c.execute("INSERT INTO server_gap (started, ended) VALUES ('2026-01-05T00:00:00+00:00', '2026-01-06T00:00:00+00:00')")
    c.commit()
    c.close()
    assert by_id(seeded.get(url).json())["A-05"]["median_run_min"] == 0


def _ins(c, pid, table, **kw):
    """One row in `table` of project `pid`, like the helper inside _seed."""
    kw = {"project_id": pid, **kw}
    c.execute(f"INSERT INTO {table} ({', '.join(kw)}) VALUES ({', '.join('?' * len(kw))})", list(kw.values()))


def test_no_build_role_default(seeded):
    """With no build role left, the default is the role with the most agents."""
    c = db.connect(seeded.db_path)
    c.execute("UPDATE role SET mode = 'plan' WHERE project_id = 'demo' AND mode = 'build'")
    c.commit()
    c.close()
    body = seeded.get("/v1/projects/demo/compare").json()
    assert body["role"] == "backend-dev"  # advisor sorts first by id but has one agent
    assert [r["agent"]["id"] for r in body["agents"]] == ["A-05", "A-90", "A-91"]


def test_only_skipped_results_give_null(seeded):
    """An agent whose only test results are skipped gets test_fail_rate null, not 0."""
    c = db.connect(seeded.db_path)
    now = db.now()
    _ins(c, "demo", "task", id="T-8", uid=db.new_uid(), phase_id="build", title="T-8", status="done",
         agent_id="A-91", branch="task/T-8", created_by="test", created_at=now)
    _ins(c, "demo", "test_result", uid=db.new_uid(), task_id="T-8", kind="tests", command="pytest",
         outcome="skipped", ran_at=now)
    c.commit()
    c.close()
    a91 = by_id(seeded.get("/v1/projects/demo/compare?role=backend-dev").json())["A-91"]
    assert a91["test_fail_rate"] is None


def test_other_project_not_counted(seeded):
    """Runs, tasks, reviews, test results, stuck counts and cost of another project stay out, even when ids repeat."""
    c = db.connect(seeded.db_path)
    now = db.now()
    c.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES (?, ?, ?, ?, ?)",
              ("other", db.new_uid(), "Other", "other-repo", now))
    # task and run ids are numbered per project in real use, so they can repeat across projects
    _ins(c, "other", "agent", id="A-05", uid=db.new_uid(), role_id="backend-dev", stage_name="Other A-05",
         def_status="active", created_by="test", created_at=now)
    _ins(c, "other", "run", id="R-1", uid=db.new_uid(), agent_id="A-05", mode="build", status="finished",
         started_at=T0 + "08:00:00", ended_at=T0 + "09:00:00", created_at=now)
    _ins(c, "other", "usage_record", uid=db.new_uid(), run_id="R-1", ts=now, model="m",
         cost_estimate_usd_micro=9_000_000, created_at=now)
    _ins(c, "other", "task", id="T-1", uid=db.new_uid(), phase_id="build", title="T-1", status="done",
         agent_id="A-05", branch="task/T-1", created_by="test", created_at=now)
    _ins(c, "other", "review", uid=db.new_uid(), task_id="T-1", verdict="changes", created_at=T0 + "09:30:00")
    _ins(c, "other", "test_result", uid=db.new_uid(), task_id="T-1", kind="tests", command="pytest",
         outcome="fail", ran_at=now)
    _ins(c, "other", "approval", id="AP-other", uid=db.new_uid(), gate="stuck", title="stuck", agent_id="A-05",
         payload='{"reason": "ended without done"}', configured_mode="human", mode="human", created_at=now)
    c.commit()
    c.close()
    a = by_id(seeded.get("/v1/projects/demo/compare?role=backend-dev").json())["A-05"]
    assert (a["runs"], a["tasks_done"], a["tasks_open"]) == (3, 2, 1)
    assert a["first_pass"] == pytest.approx(0.5)
    assert a["cost_usd"] == pytest.approx(2.0)
    assert a["median_run_min"] == pytest.approx(20.0)
    assert a["test_fail_rate"] == pytest.approx(1 / 3)
    assert a["stuck"] == 1


def test_role_without_agents(seeded):
    """A role with no agents answers 200 with an empty agents list."""
    c = db.connect(seeded.db_path)
    c.execute("DELETE FROM agent WHERE project_id = 'demo' AND id = 'A-13'")  # the fetcher role's only agent
    c.commit()
    c.close()
    r = seeded.get("/v1/projects/demo/compare?role=fetcher")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["role"] == "fetcher" and body["agents"] == []


def test_same_time_reviews_insert_order(seeded):
    """Two reviews with one timestamp: the one inserted first is the first review."""
    c = db.connect(seeded.db_path)
    now = db.now()
    _ins(c, "demo", "task", id="T-7", uid=db.new_uid(), phase_id="build", title="T-7", status="done",
         agent_id="A-91", branch="task/T-7", created_by="test", created_at=now)
    _ins(c, "demo", "review", uid=db.new_uid(), task_id="T-7", verdict="approve", created_at=T0 + "10:00:00")
    _ins(c, "demo", "review", uid=db.new_uid(), task_id="T-7", verdict="changes", created_at=T0 + "10:00:00")
    c.commit()
    c.close()
    a91 = by_id(seeded.get("/v1/projects/demo/compare?role=backend-dev").json())["A-91"]
    assert a91["first_pass"] == 1.0
