"""Global cap, fair share and the new-project wizard."""

import subprocess

import pytest
from fastapi.testclient import TestClient

from moshpit.api import create_app
from moshpit.gates import tasks as gate_tasks
from moshpit.runs.manager import _env_cap
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests.conftest import run_git
from tests.run_env import Env
from tests.test_runs import hang_behavior, run


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch, global_cap=2)
    yield e
    e.close()


def add_project(env, tmp_path, pid="other"):
    repo = tmp_path / pid
    repo.mkdir()
    run_git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("x\n")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "init")
    write_template(repo, pid.title(), pid)
    sync_project(env.conn, repo)


def task(env, pid):
    tid = gate_tasks.create_task(env.conn, pid, "work", actor_id="t")
    env.conn.execute("UPDATE task SET status='ready', description='tiny' WHERE project_id=? AND id=?", (pid, tid))
    env.conn.commit()
    return tid


def live_count(env, pid):
    return sum(1 for k in env.mgr.live if k[0] == pid)


def test_fair_share_b_starts_before_a_third(env, tmp_path):
    add_project(env, tmp_path)
    env.sdk.behavior = hang_behavior()

    async def go():
        a1 = await env.mgr.start_run("demo", "A-02", task(env, "demo"))
        await env.mgr.start_run("demo", "A-03", task(env, "demo"))
        for agent in ("A-04", "A-05", "A-06"):
            r = await env.mgr.start_run("demo", agent, task(env, "demo"))
            assert r["state"] == "queued"
        rb = await env.mgr.start_run("other", "A-05", task(env, "other"))
        assert rb["state"] == "queued"
        assert env.mgr.queued()[0]["project_id"] == "other"  # B has 0 running, A has 2: B is first
        await env.mgr.stop("demo", a1["id"])
        await env.until(lambda: live_count(env, "other") == 1)
        assert live_count(env, "demo") == 1
        assert [x["agent_id"] for x in env.mgr.queued("demo")] == ["A-04", "A-05", "A-06"]
        await env.mgr.stop_all()

    run(go())


def test_global_cap_across_projects(env, tmp_path):
    add_project(env, tmp_path)
    env.sdk.behavior = hang_behavior()

    async def go():
        await env.mgr.start_run("demo", "A-02", task(env, "demo"))
        await env.mgr.start_run("other", "A-02", task(env, "other"))
        r = await env.mgr.start_run("demo", "A-03", task(env, "demo"))
        assert r["state"] == "queued" and len(env.mgr.live) == 2
        await env.mgr.stop_all()

    run(go())


def test_cap_defaults_from_env(monkeypatch):
    monkeypatch.setenv("MOSHPIT_MAX_AGENTS", "7")
    assert _env_cap() == 7
    monkeypatch.setenv("MOSHPIT_MAX_AGENTS", "many")
    assert _env_cap() is None
    monkeypatch.delenv("MOSHPIT_MAX_AGENTS")
    assert _env_cap() is None


def test_global_queue_endpoint(env, tmp_path):
    add_project(env, tmp_path)
    env.conn.execute("UPDATE project SET share = 2 WHERE id = 'other'")
    env.conn.commit()
    env.sdk.behavior = hang_behavior()

    async def go():
        await env.mgr.start_run("demo", "A-02", task(env, "demo"))
        await env.mgr.start_run("demo", "A-03", task(env, "demo"))
        await env.mgr.start_run("other", "A-02", task(env, "other"))
        out = env.mgr.overview_queue()
        await env.mgr.stop_all()
        return out

    out = run(go())
    assert out["cap"] == 2 and out["running"] == 2
    assert out["queued"] == [{"project_id": "other", "run_id": "A-02.1", "agent_id": "A-02", "position": 1}]
    assert out["by_project"] == [
        {"project_id": "demo", "running": 2, "share": 1.0, "cap": 6},
        {"project_id": "other", "running": 0, "share": 2.0, "cap": 6},
    ]


def _split_after(env, tmp_path, starts, share_other=2, cap=6):
    add_project(env, tmp_path)
    env.conn.execute("UPDATE project SET share = ? WHERE id = 'other'", (share_other,))
    env.conn.commit()
    env.mgr.global_cap = cap
    env.sdk.behavior = hang_behavior()

    async def go():
        for pid, agent in starts:
            await env.mgr.start_run(pid, agent, task(env, pid))
        out = env.mgr.overview_queue()
        await env.mgr.stop_all()
        return out

    return run(go())


def test_split_of_two_busy_projects_with_shares_one_and_two(env, tmp_path):
    out = _split_after(env, tmp_path, [("demo", "A-02"), ("demo", "A-03"), ("other", "A-02"), ("other", "A-03"),
                                       ("other", "A-04"), ("other", "A-05")])
    assert out["split"] == [{"project_id": "demo", "running": 2, "of": 6, "share": 1.0},
                            {"project_id": "other", "running": 4, "of": 6, "share": 2.0}]


def test_split_is_hidden_with_one_busy_project(env, tmp_path):
    out = _split_after(env, tmp_path, [("demo", "A-02"), ("demo", "A-03")])
    assert out["split"] == []


def test_a_queued_project_counts_as_busy(env, tmp_path):
    out = _split_after(env, tmp_path, [("demo", "A-02"), ("demo", "A-03"), ("demo", "A-04"), ("other", "A-02")], cap=2)
    assert [(s["project_id"], s["running"], s["of"]) for s in out["split"]] == [("demo", 2, 2), ("other", 0, 2)]


def test_split_without_a_global_cap_is_out_of_the_agents_running(env, tmp_path):
    out = _split_after(env, tmp_path, [("demo", "A-02"), ("other", "A-02"), ("other", "A-03")], cap=None)
    assert [(s["project_id"], s["running"], s["of"]) for s in out["split"]] == [("demo", 1, 3), ("other", 2, 3)]


def test_priority_gives_about_the_shares_ratio_as_slots_free_up(env, tmp_path):
    add_project(env, tmp_path)
    env.conn.execute("UPDATE project SET share = 2 WHERE id = 'other'")
    env.conn.commit()
    env.mgr.global_cap = 6
    env.sdk.behavior = hang_behavior()

    async def go():
        agents = ["A-02", "A-03", "A-04", "A-05", "A-06", "A-07", "A-08", "A-09"]
        demo_runs = [await env.mgr.start_run("demo", a, task(env, "demo")) for a in agents]
        for a in agents:
            await env.mgr.start_run("other", a, task(env, "other"))
        assert live_count(env, "demo") == 6 and live_count(env, "other") == 0  # demo got there first
        for r in demo_runs[:4]:  # slots free up one at a time and the queue refills by running/share
            await env.mgr.stop("demo", r["id"])
            await env.until(lambda: len(env.mgr.live) == 6 and live_count(env, "other") > 0)
        await env.until(lambda: (live_count(env, "demo"), live_count(env, "other")) == (2, 4))  # the 1:2 split
        await env.mgr.stop_all()

    run(go())


# wizard ---------------------------------------------------------------------------------------

@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path / "db" / "api.db")) as c:
        yield c


def test_global_queue_route(client):
    r = client.get("/v1/queue")
    assert r.status_code == 200 and r.json()["queued"] == [] and r.json()["cap"] is None


def test_project_types(client):
    types = client.get("/v1/project-types").json()
    assert [t["id"] for t in types] == ["generic", "ai", "llm", "integration", "mobile", "small"]
    assert all(t["name"] and t["description"] for t in types)


def git_out(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True).stdout.strip()


def test_create_repo_on_missing_folder(client, tmp_path):
    sent = []

    async def fake_message(pid, text, to=None, person=False):
        sent.append((pid, text, person))
        return {"started": ["analyst", "architect"], "run_ids": {}}

    client.app.state.flow.discovery_message = fake_message
    path = tmp_path / "new" / "shop"
    r = client.post("/v1/projects", json={"name": "Shop", "repo_path": str(path), "create_repo": True,
                                          "project_type": "llm", "share": 2.5, "first_message": "A tiny shop"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert sent == [(body["id"], "A tiny shop", True)] and body["share"] == 2.5
    assert body["discovery"]["started"] == ["analyst", "architect"]
    assert (path / ".git").exists() and (path / ".moshpit" / "project.yaml").exists()
    yaml_text = (path / ".moshpit" / "project.yaml").read_text()
    assert "discovery:\n  type: llm" in yaml_text and "share: 2.5" in yaml_text
    assert git_out(path, "branch", "--show-current") == "main"
    log = git_out(path, "log", "--format=%s")
    assert "Add moshpit project definition" in log and "Initial commit" in log
    assert git_out(path, "status", "--porcelain") == ""


def test_create_repo_in_empty_folder(client, tmp_path):
    path = tmp_path / "empty"
    path.mkdir()
    r = client.post("/v1/projects", json={"name": "Empty", "repo_path": str(path), "create_repo": True})
    assert r.status_code == 201 and (path / ".git").exists()
    assert "discovery" not in r.json()


def test_create_repo_refusals(client, tmp_path):
    full = tmp_path / "full"
    full.mkdir()
    (full / "notes.txt").write_text("x")
    r = client.post("/v1/projects", json={"name": "Full", "repo_path": str(full), "create_repo": True})
    assert r.status_code == 409 and r.json()["error"]["code"] == "REPO_NOT_EMPTY"
    assert not (full / ".git").exists()
    r = client.post("/v1/projects", json={"name": "Gone", "repo_path": str(tmp_path / "gone")})
    assert r.status_code == 400 and not (tmp_path / "gone").exists()
    r = client.post("/v1/projects", json={"name": "Bad", "repo_path": str(tmp_path / "bad"), "create_repo": True,
                                          "project_type": "nope"})
    assert r.status_code == 422 and not (tmp_path / "bad").exists()
    for share in (0, -1):
        r = client.post("/v1/projects", json={"name": "Bad", "repo_path": str(tmp_path / "bad"),
                                              "create_repo": True, "share": share})
        assert r.status_code == 422
    assert client.get("/v1/projects").json()["items"] == []


def test_type_and_share_on_existing_repo(client, repo):
    r = client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo), "project_type": "mobile",
                                          "share": 3})
    assert r.status_code == 201 and r.json()["share"] == 3.0
    assert "type: mobile" in (repo / ".moshpit" / "project.yaml").read_text()


def test_overview_lists_every_project_with_phase_and_next_action(client, tmp_path):
    for name in ("Alpha", "Beta"):
        r = client.post("/v1/projects", json={"name": name, "repo_path": str(tmp_path / name.lower()),
                                              "create_repo": True})
        assert r.status_code == 201, r.text
    body = client.get("/v1/overview").json()
    assert [p["name"] for p in body["projects"]] == ["Alpha", "Beta"]
    for p in body["projects"]:
        assert p["phase"] == "discovery" and p["pending_approvals"] == 0 and p["agents_running"] == 0
        assert p["agents_total"] > 0 and p["next"] and p["progress"]["total"] >= 1
    assert body["queue"]["running"] == 0 and body["queue"]["cap"] is None and "meter" in body
