"""The dispatcher starts ready tasks by itself under the rules, with reasons and audit events (L-63)."""

import pytest

from tests.flow_env import make_api, noop

THREE = {"milestones": [{"id": "M1", "name": "Core", "items": [
    {"id": "R-1", "title": "Add", "spec": "1. add works.",
     "tasks": [{"title": "Add", "owns": ["add.py"], "description": "a", "role": "backend-dev"}]},
    {"id": "R-2", "title": "Sub", "spec": "1. sub works.",
     "tasks": [{"title": "Sub", "owns": ["sub.py"], "description": "b", "role": "backend-dev"}]},
    {"id": "R-3", "title": "Page", "spec": "1. page works.",
     "tasks": [{"title": "Page", "owns": ["page.tsx"], "description": "c", "role": "frontend-dev"}]}]}]}


@pytest.fixture
def ready3(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.sign_discovery()
        f.approve_design()

        async def planner(c, text, tools):
            await tools.plan_write(THREE)
        f.script.on["planner"] = planner
        for role in ("backend-dev", "frontend-dev"):
            f.script.on[role] = noop
        f.ok(f.post("/planning/start"), 201)
        f.until(lambda: len(f.approvals("spec")) == 3, "spec gates")
        for a in f.approvals("spec"):
            f.ok(f.decide(a["id"]))
        yield f


def ids(f):
    return [t["id"] for t in f.get("/tasks").json()["items"]]


def test_status_shows_next_pick_and_reasons_then_a_pass_starts_what_passes(ready3):
    f = ready3
    t1, t2, t3 = ids(f)
    s = f.ok(f.get("/build/dispatcher"))
    assert s["state"] == "on" and s["next"]["task_id"] == t1
    waiting = {w["task_id"]: w["reason"] for w in s["waiting"]}
    assert waiting == {t2: "no free backend-dev agent"}  # t1 takes the only backend-dev; t2 does not block t3
    r = f.ok(f.post("/build/dispatcher/pass"))
    assert [x["task_id"] for x in r["started"]] == [t1, t3]
    assert r["waiting"] == [{"task_id": t2, "reason": "no free backend-dev agent"}]
    hist = f.ok(f.get("/build/dispatcher"))["history"]
    assert [h["task_id"] for h in hist] == [t3, t1] and all(h["run_id"] for h in hist)
    acts = [(a["action"], a["object_id"]) for a in f.get("/audit").json()["items"] if a["actor_id"] == "dispatcher"]
    assert ("dispatched", t1) in acts and ("dispatched", t3) in acts and ("dispatch waits", t2) in acts


def test_pause_and_task_hold_need_a_reason_and_are_audited(ready3):
    f = ready3
    t1, t2, t3 = ids(f)
    assert f.post("/build/dispatcher/pause", json={"reason": " "}).status_code == 422
    s = f.ok(f.post("/build/dispatcher/pause", json={"reason": "seat near the limit"}))
    assert s["state"] == "paused" and s["next"] is None
    assert all(w["reason"].startswith("dispatch paused by ") and w["reason"].endswith(": seat near the limit")
               for w in s["waiting"])
    assert f.ok(f.post("/build/dispatcher/pass"))["started"] == []
    assert f.post("/build/dispatcher/resume").status_code == 422  # a resume needs a reason too
    f.ok(f.post("/build/dispatcher/resume", json={"reason": "the PO answered"}))
    s = f.ok(f.post(f"/tasks/{t1}/dispatch-hold", json={"reason": "waits for a PO answer"}))
    assert s["next"]["task_id"] == t2
    assert {w["task_id"]: w["reason"] for w in s["waiting"]}[t1].endswith(": waits for a PO answer")
    s = f.ok(f.c.request("DELETE", f.p + f"/tasks/{t1}/dispatch-hold", json={"reason": "answered"}))
    assert s["next"]["task_id"] == t1
    acts = [a["action"] for a in f.get("/audit").json()["items"]]
    for a in ("paused dispatch", "resumed dispatch", "held task from dispatch", "released task to dispatch"):
        assert a in acts


def test_plan_holds_open_gates_and_owns_overlap_make_a_task_wait(ready3):
    f = ready3
    t1, t2, t3 = ids(f)
    flow = f.c.app.state.flow
    with flow.conn() as c:
        c.execute("UPDATE task SET status = 'building', owns = '[\"page.tsx\"]' WHERE project_id='demo' AND id=?", (t1,))
        c.execute("UPDATE roadmap_item SET after_items = '[\"R-1\"]' WHERE project_id='demo' AND id='R-2'")
        c.commit()
    waiting = {w["task_id"]: w["reason"] for w in f.ok(f.get("/build/dispatcher"))["waiting"]}
    assert waiting[t2] == "waits for R-1"
    assert waiting[t3] == f"owns overlap with {t1} (page.tsx)"


def test_pause_and_holds_survive_a_restart(ready3):
    from moshpit.flow.dispatcher import Dispatcher
    f = ready3
    t1, t2, t3 = ids(f)
    f.ok(f.post("/build/dispatcher/pause", json={"reason": "night"}))
    f.ok(f.post(f"/tasks/{t2}/dispatch-hold", json={"reason": "waits for the PO"}))
    fresh = Dispatcher(f.c.app.state.flow)
    s = fresh.status("demo")
    assert s["state"] == "paused" and s["paused"]["reason"] == "night" and s["holds"][t2]["reason"] == "waits for the PO"
    fresh.resume("demo", "t", "test over")
    assert fresh.status("demo")["next"]["task_id"] == t1


def test_auto_dispatch_starts_tasks_when_their_spec_gates_are_approved(tmp_path, repo, monkeypatch):
    """No operator call: approving the specs makes tasks ready, and the dispatcher starts them (L-63)."""
    client, f = make_api(tmp_path, repo, monkeypatch, dispatch_auto=True)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.sign_discovery()
        f.approve_design()

        async def planner(c, text, tools):
            await tools.plan_write(THREE)
        f.script.on["planner"] = planner
        for role in ("backend-dev", "frontend-dev"):
            f.script.on[role] = noop
        f.ok(f.post("/planning/start"), 201)
        f.until(lambda: len(f.approvals("spec")) == 3, "spec gates")
        for a in f.approvals("spec"):
            f.ok(f.decide(a["id"]))
        t1, t2, t3 = ids(f)
        # t1 and t2 are both backend-dev with one free agent. Passes run between the three approvals, so which of
        # them starts first depends on timing (MOSH-76); the frontend task t3 always starts.
        f.until(lambda: len({h["task_id"] for h in f.get("/build/dispatcher").json()["history"]} & {t1, t2}) == 1
                and t3 in {h["task_id"] for h in f.get("/build/dispatcher").json()["history"]}, "auto dispatch")
        done = [a["object_id"] for a in f.get("/audit").json()["items"] if a["action"] == "dispatched"]
        assert len(done) == 2 and t3 in done and len(set(done) & {t1, t2}) == 1  # each started once
        waiting = f.get("/build/dispatcher").json()["waiting"]
        assert [w["task_id"] for w in waiting] == list({t1, t2} - set(done))  # the other backend task waits
        assert "no free backend-dev agent" in waiting[0]["reason"]


def test_two_passes_at_once_start_each_task_once(ready3):
    import asyncio
    f = ready3
    t1, t2, t3 = ids(f)
    d = f.c.app.state.flow.dispatcher

    async def both():
        return await asyncio.gather(d.run_pass("demo"), d.run_pass("demo"))

    a, b = f.c.portal.call(both) if hasattr(f.c, "portal") and f.c.portal else asyncio.run(both())
    started = [x["task_id"] for x in a["started"] + b["started"]]
    assert sorted(started) == sorted([t1, t3])


def test_a_seat_at_its_pause_point_starts_nothing_new(ready3):
    f = ready3
    mgr = f.c.app.state.runs
    mgr.seats["default"] = {"windows": {"five_hour": {"utilization": 0.99, "resets_at": mgr._clock() + 3600}}}
    mgr.seats["someone-else"] = {"windows": {"five_hour": {"utilization": 0.10, "resets_at": mgr._clock() + 3600}}}
    s = f.ok(f.get("/build/dispatcher"))
    assert s["next"] is None and all("seat default" in w["reason"] for w in s["waiting"])
    assert f.ok(f.post("/build/dispatcher/pass"))["started"] == []


def test_another_seat_at_its_limit_does_not_block(ready3):
    f = ready3
    mgr = f.c.app.state.runs
    mgr.seats["someone-else"] = {"windows": {"five_hour": {"utilization": 0.99, "resets_at": mgr._clock() + 3600}}}
    s = f.ok(f.get("/build/dispatcher"))
    assert s["next"] is not None and not any("seat" in (w["reason"] or "") for w in s["waiting"])
