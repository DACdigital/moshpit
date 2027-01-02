"""A merge held until another task has merged: no builder and no review while it waits, one new merge gate after."""

import pytest

from moshpit import digest
from moshpit.flow import stall
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from tests.test_merge_rejected_again import _merge_gates, _start


@pytest.fixture
def build_flow(build_api):
    client, f = build_api(auto_merge_request=True)
    with client:
        yield f


def _other_task(f, tid: str, status: str = "ready") -> str:
    f.c.portal.call(_copy, f, tid, status)
    return "T-99"


async def _copy(f, tid: str, status: str, new: str = "T-99") -> None:
    with f.c.app.state.flow.conn() as c:
        cols = [r[1] for r in c.execute("PRAGMA table_info(task)")]
        row = dict(c.execute("SELECT * FROM task WHERE id = ?", (tid,)).fetchone())
        row |= {"id": new, "status": status, "agent_id": None, "branch": "task/t-99", "uid": f"uid-{new}", "owns": "[]"}
        c.execute(f"INSERT INTO task ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", [row[k] for k in cols])
        c.commit()


def _set(f, tid: str, status: str) -> None:
    f.c.portal.call(_move, f, tid, status)


async def _move(f, tid: str, status: str) -> None:
    flow = f.c.app.state.flow
    with flow.conn() as c:
        c.execute("UPDATE task SET status = ? WHERE id = ?", (status, tid))
        c.commit()
    await flow.release_holds("demo")


def _hold(f, until: str):
    return f.post(f"/approvals/{f.approvals('merge')[0]['id']}/decide", json={"outcome": "hold", "until": until})


def _held_task(f) -> tuple[str, str, dict]:
    tid, n = _start(f, changes_each_time=False)
    f.until(lambda: f.approvals("merge"), "the merge gate")
    return tid, _other_task(f, tid), n


def test_a_hold_starts_nothing_and_the_merged_task_raises_one_gate(build_flow):
    f = build_flow
    tid, other, n = _held_task(f)
    f.ok(_hold(f, other))
    flow = f.c.app.state.flow
    f.c.portal.call(flow.stalled_pass)  # also what a restart of the server runs
    f.c.portal.call(flow._auto_merge_request, "demo", tid)  # what a retried review step would do
    assert n == {"reviews": 1, "builds": 1}
    assert f.task(tid)["status"] == "review" and len(_merge_gates(f, tid)) == 1
    with flow.conn() as c:
        assert tid in stall.covered(c, "demo", None, None)
        assert f"(merge waits for {other})" in digest.build_digest(c, "demo")
        with pytest.raises(GateError, match="waits for"):
            flow.request_merge(c, "demo", tid)
    _set(f, other, "done")
    f.until(lambda: f.approvals("merge"), "the new merge gate")
    assert n == {"reviews": 1, "builds": 1} and len(_merge_gates(f, tid)) == 2


def test_a_hold_on_a_merged_task_asks_at_once(build_flow):
    f = build_flow
    tid, other, _ = _held_task(f)
    _set(f, other, "done")
    f.ok(_hold(f, other))
    f.until(lambda: len(_merge_gates(f, tid)) == 2 and f.approvals("merge"), "the new merge gate")


def test_a_cancelled_task_drops_the_hold_and_a_stuck_one_is_told_once(build_flow):
    f = build_flow
    tid, other, _ = _held_task(f)
    f.ok(_hold(f, other))
    flow, told = f.c.app.state.flow, []

    async def ask(pid, text):
        told.append(text)

    flow._ask_lead = ask
    _set(f, other, "stuck")
    _set(f, other, "stuck")
    assert len(told) == 1 and "is stuck" in told[0]
    _set(f, other, "cancelled")
    f.until(lambda: f.approvals("merge"), "the merge is asked again")
    assert "is cancelled" in told[1]


def test_a_hold_that_cannot_end_is_refused(build_flow):
    f = build_flow
    tid, other, _ = _held_task(f)
    for until in ("T-404", tid):
        assert _hold(f, until).status_code == 422
    with f.c.app.state.flow.conn() as c:
        c.execute("INSERT INTO merge_hold (project_id, task_id, waits_for, gate_id, by, created_at) VALUES"
                  " ('demo', ?, ?, 'AP-0', 'x', 'now')", (other, tid))
        c.commit()
    assert _hold(f, other).json()["error"]["code"] == "HOLD_CYCLE"
    _set(f, other, "cancelled")
    assert _hold(f, other).status_code == 422
    assert f.approvals("merge")


def test_a_send_back_ends_the_hold(build_flow):
    f = build_flow
    tid, other, n = _held_task(f)
    f.ok(_hold(f, other))
    f.c.portal.call(f.c.app.state.flow._send_back, "demo", tid, "one more change")
    assert not f.sql("SELECT 1 FROM merge_hold")


def test_the_lead_can_hold(build_flow):
    f = build_flow
    tid, other, _ = _held_task(f)
    flow, gate = f.c.app.state.flow, f.approvals("merge")[0]["id"]

    async def hold():
        with flow.conn() as c:
            c.execute("UPDATE approval SET mode = 'lead' WHERE id = ?", (gate,))
            c.commit()
            assert f"moshpit_decide({gate}, hold" in digest.approval_message(c, "demo", gate)
            approvals.decide(c, flow.bus, "demo", gate, "hold", decider_kind="lead", decider_id="A-01",
                             note="nothing to change", until=other, effects=lambda a: flow.after_decision(c, a))

    f.c.portal.call(hold)
    assert f.sql("SELECT waits_for FROM merge_hold") and f.task(tid)["status"] == "review"


def test_the_roadmap_shows_what_the_merge_waits_for(build_flow):
    f = build_flow
    tid, other, _ = _held_task(f)
    f.ok(_hold(f, other))
    phases = f.ok(f.c.get("/v1/projects/demo/roadmap/view"))["phases"]
    mine = [t for p in phases for i in p["items"] for t in i["tasks"] if t["id"] == tid]
    assert other in mine[0]["waits_for"]


@pytest.mark.parametrize("how", ["a merge", "the stalled pass"])
def test_the_named_task_merged_ends_the_hold(build_flow, how):
    f = build_flow
    tid, other, _ = _held_task(f)
    f.ok(_hold(f, other))
    flow = f.c.app.state.flow

    async def merged():
        with flow.conn() as c:
            c.execute("UPDATE task SET status = 'done' WHERE id = ?", (other,))
            c.commit()
            if how == "a merge":
                flow._merge_on_checked_main = lambda *a: {"merge_commit": "x", "branches": [], "task": {}}
                flow._merge(c, "demo", other)
        if how != "a merge":
            await flow.stalled_pass()

    f.c.portal.call(merged)
    f.until(lambda: f.approvals("merge"), "the new merge gate")
    assert not f.sql("SELECT 1 FROM merge_hold")


def test_only_a_merge_is_held(build_flow):
    f = build_flow
    tid, other, _ = _held_task(f)
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE approval SET gate = 'risky' WHERE gate = 'merge'")
        c.commit()
        gate = c.execute("SELECT id FROM approval WHERE gate = 'risky'").fetchone()["id"]
    r = f.post(f"/approvals/{gate}/decide", json={"outcome": "hold", "until": other})
    assert r.json()["error"]["code"] == "HOLD_MERGE_ONLY"


@pytest.mark.parametrize("why", ["the same files", "the same files, in no item", "its tests", "an earlier item"])
def test_a_named_task_that_waits_for_this_one_is_refused(build_flow, why):
    f = build_flow
    tid, other, _ = _held_task(f)
    with f.c.app.state.flow.conn() as c:
        if why.startswith("the same files"):
            c.execute("UPDATE task SET owns = (SELECT owns FROM task WHERE id = ?) WHERE id = ?", (tid, other))
            if why.endswith("in no item"):  # no plan order names the held task: only the shared files do
                c.execute("UPDATE task SET item_id = NULL WHERE id = ?", (other,))
        elif why == "its tests":  # the test task of the held task's item, which runs on the held code
            settings = f.repo / ".moshpit" / "project.yaml"  # this project has acceptance tests off
            settings.write_text(settings.read_text().replace("acceptance: false", "acceptance: true"))
            c.execute("INSERT OR REPLACE INTO scenario_set (project_id, item_id, status, test_task_id, updated_at)"
                      " SELECT project_id, item_id, 'approved', ?, 'now' FROM task WHERE id = ?", (other, tid))
        else:
            cols = [r[1] for r in c.execute("PRAGMA table_info(roadmap_item)")]
            item = dict(c.execute("SELECT * FROM roadmap_item WHERE id = (SELECT item_id FROM task WHERE id = ?)",
                                  (tid,)).fetchone())
            item |= {"id": "R-99", "position": 99, "after_items": f'["{item["id"]}"]'}
            item |= {"uid": "later"} if "uid" in item else {}
            c.execute(f"INSERT INTO roadmap_item ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                      [item[k] for k in cols])
            c.execute("UPDATE task SET item_id = 'R-99', owns = '[]' WHERE id = ?", (other,))
        c.commit()
    assert _hold(f, other).json().get("error", {}).get("code") == "HOLD_DEADLOCK"


def test_cancelling_the_named_task_releases_at_once(build_flow):
    f = build_flow
    tid, other, _ = _held_task(f)
    f.ok(_hold(f, other))
    f.ok(f.post(f"/tasks/{other}/transition", json={"to": "cancelled"}))
    f.until(lambda: len(_merge_gates(f, tid)) == 2 and f.approvals("merge"), "the merge is asked again")


def test_a_move_back_to_building_ends_the_hold(build_flow):
    f = build_flow
    tid, other, _ = _held_task(f)
    f.ok(_hold(f, other))
    f.ok(f.post(f"/tasks/{tid}/transition", json={"to": "building"}))
    assert not f.sql("SELECT 1 FROM merge_hold")


def test_a_deadlock_through_a_hold_and_the_plan_order_is_refused(build_flow):
    f = build_flow
    tid, other, _ = _held_task(f)
    f.c.portal.call(_copy, f, tid, "building", "T-98")  # T-98 waits for T-99 by the plan, T-99 is held for tid
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET owns = '[\"x.py\"]' WHERE id IN (?, 'T-98')", (other,))
        c.execute("INSERT INTO merge_hold (project_id, task_id, waits_for, gate_id, by, created_at) VALUES"
                  " ('demo', ?, ?, 'AP-0', 'x', 'now')", (other, tid))
        c.commit()
    assert _hold(f, "T-98").json().get("error", {}).get("code") == "HOLD_DEADLOCK"


def test_a_review_retry_keeps_the_hold(build_flow):
    f = build_flow
    tid, other, _ = _held_task(f)
    f.ok(_hold(f, other))
    flow = f.c.app.state.flow
    f.c.portal.call(flow.review_step_failed, "demo", tid, "X", "it broke")
    f.ok(f.post(f"/tasks/{tid}/retry-review"))
    assert f.sql("SELECT 1 FROM merge_hold")


def test_a_named_task_merged_while_the_held_one_is_stuck_is_released_by_the_retry(build_flow):
    f = build_flow
    tid, other, _ = _held_task(f)
    f.ok(_hold(f, other))
    flow = f.c.app.state.flow
    f.c.portal.call(flow.review_step_failed, "demo", tid, "X", "it broke")
    _set(f, other, "done")
    assert f.sql("SELECT 1 FROM merge_hold")  # a stuck task keeps it
    f.ok(f.post(f"/tasks/{tid}/retry-review"))
    f.until(lambda: f.approvals("merge"), "the merge is asked again")
    assert not f.sql("SELECT 1 FROM merge_hold")
