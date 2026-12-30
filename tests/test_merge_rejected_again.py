"""The lead rejects a merge for a reason the builder cannot fix. No new round starts on the approved commit while it is
unchanged, and rejections in a row stop the task."""

import pytest

from moshpit.flow import retry
from moshpit.gates import approvals
from tests.flow_env import GOOD_ADD, PLAN, commit_in

STOP_AFTER = 14  # the fake lead goes silent, so a flow without a limit still ends the test


@pytest.fixture
def build_flow(build_api):
    client, f = build_api(auto_merge_request=True)
    with client:
        yield f


def _start(f, changes_each_time: bool) -> tuple[str, dict]:
    """A task whose reviewer always approves. The builder commits once, or a new commit each time it is sent back."""
    n = {"reviews": 0, "builds": 0}

    async def builder(client, text, tools):
        n["builds"] += 1
        if n["builds"] == 1:
            commit_in(client.options.cwd, {"add.py": GOOD_ADD})
        elif changes_each_time:
            commit_in(client.options.cwd, {"add.py": GOOD_ADD + f"# {n['builds']}\n"})
        await tools.done("implemented", [])

    async def reviewer(client, text, tools):
        n["reviews"] += 1
        await tools.review_report("approve", "fine", [])

    f.script.on["backend-dev"] = builder
    f.script.on["reviewer"] = reviewer
    tid = f.plan_and_approve_specs(PLAN)[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    return tid, n


def _lead_rejects(f, gate_id: str) -> None:
    flow = f.c.app.state.flow

    def work():
        with flow.conn() as c:
            c.execute("UPDATE approval SET mode = 'lead' WHERE project_id = 'demo' AND id = ?", (gate_id,))
            c.commit()
            approvals.decide(c, flow.bus, "demo", gate_id, "reject", decider_kind="lead", decider_id="A-01",
                             note="no code change needed, hold until the other task lands",
                             effects=lambda a: flow.after_decision(c, a))

    f.c.portal.call(work)


def _merge_gates(f, tid: str) -> list:
    return f.sql("SELECT id FROM approval WHERE gate = 'merge' AND task_id = ?", tid)


def test_no_new_round_on_an_approved_commit_that_is_unchanged(build_flow):
    f = build_flow
    tid, n = _start(f, changes_each_time=False)
    f.until(lambda: f.approvals("merge"), "the merge gate")
    _lead_rejects(f, f.approvals("merge")[0]["id"])
    f.until(lambda: n["builds"] == 2, "the builder's answer")
    f.until(lambda: n["reviews"] > 1 or f.task(tid)["status"] == "stuck", "a second review, or the task waits",
            wait_s=20)
    assert n["reviews"] == 1
    assert len(_merge_gates(f, tid)) == 1


def test_merge_rejections_in_a_row_stop_the_task(build_flow):
    f = build_flow
    tid, n = _start(f, changes_each_time=True)
    for i in range(STOP_AFTER):
        f.until(lambda: f.approvals("merge") or f.task(tid)["status"] == "stuck", f"merge gate {i + 1} or stuck")
        if f.task(tid)["status"] == "stuck":
            break
        _lead_rejects(f, f.approvals("merge")[0]["id"])
    assert f.task(tid)["status"] == "stuck"
    assert len(_merge_gates(f, tid)) <= retry.ROUNDS_CAP
