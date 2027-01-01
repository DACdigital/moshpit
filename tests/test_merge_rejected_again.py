"""The lead rejects a merge for a reason the builder cannot fix. No new round starts on the approved commit while it is
unchanged, and rejections in a row stop the task."""

import pytest

from moshpit.flow import retry
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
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


def _lead_rejects(f, gate_id: str, kind: str = "lead") -> None:
    flow = f.c.app.state.flow

    def work():
        with flow.conn() as c:
            c.execute("UPDATE approval SET mode = ? WHERE project_id = 'demo' AND id = ?", (kind, gate_id))
            c.commit()
            approvals.decide(c, flow.bus, "demo", gate_id, "reject", decider_kind=kind, decider_id="A-01",
                             note="no code change needed, hold until the other task lands",
                             effects=lambda a: flow.after_decision(c, a))

    f.c.portal.call(work)


def _merge_gates(f, tid: str) -> list:
    return f.sql("SELECT id FROM approval WHERE gate = 'merge' AND task_id = ?", tid)


def test_no_new_round_on_an_approved_commit_that_is_unchanged(build_flow):
    f = build_flow
    tid, n = _start(f, changes_each_time=False)
    f.until(lambda: f.approvals("merge"), "the merge gate")
    flow, checked = f.c.app.state.flow, []
    run_checks = flow.run_checks

    async def counted(*a, **k):
        checked.append(a)
        return await run_checks(*a, **k)

    flow.run_checks = counted
    _lead_rejects(f, f.approvals("merge")[0]["id"])
    f.until(lambda: n["builds"] == 2, "the builder's answer")
    f.until(lambda: n["reviews"] > 1 or f.task(tid)["status"] == "stuck", "a second review, or the task waits",
            wait_s=20)
    assert n["reviews"] == 1
    assert checked == []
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


def _reject_next(f, tid: str, kind: str = "lead") -> None:
    f.until(lambda: f.approvals("merge") or f.task(tid)["status"] == "stuck", "a merge gate or stuck")
    _lead_rejects(f, f.approvals("merge")[0]["id"], kind)


def _stuck(f, tid: str) -> None:
    f.until(lambda: f.task(tid)["status"] == "stuck", "the task waits")


def test_a_moved_main_asks_the_merge_again_without_a_review(build_flow):
    f = build_flow
    tid, n = _start(f, changes_each_time=False)
    build = f.script.on["backend-dev"]

    async def builder(client, text, tools):
        if n["builds"] == 1:
            commit_in(f.repo, {"other.py": "x = 1\n"})
        await build(client, text, tools)

    f.script.on["backend-dev"] = builder
    _reject_next(f, tid)
    f.until(lambda: len(_merge_gates(f, tid)) == 2 and f.approvals("merge"), "a second merge gate")
    assert n["reviews"] == 1


def test_a_person_retry_reviews_the_unchanged_commit_again(build_flow):
    f = build_flow
    tid, n = _start(f, changes_each_time=False)
    _reject_next(f, tid)
    _stuck(f, tid)
    f.ok(f.post(f"/tasks/{tid}/retry-review"))
    f.until(lambda: f.approvals("merge"), "the merge is asked again")
    assert n["reviews"] == 2


def test_a_person_rejection_does_not_count_and_resets_the_count(build_flow):
    f = build_flow
    tid, _ = _start(f, changes_each_time=True)
    for kind in ("lead", "lead", "human", "lead", "lead"):
        _reject_next(f, tid, kind)
    f.until(lambda: f.approvals("merge"), "still not stopped")
    _reject_next(f, tid)
    _stuck(f, tid)
    assert len(_merge_gates(f, tid)) == 6


def test_the_guard_holds_when_a_review_is_started_directly(build_flow):
    f = build_flow
    tid, n = _start(f, changes_each_time=False)
    flow = f.c.app.state.flow

    async def checks_only(pid, tid):
        await flow.run_checks(pid, tid, auto=True)

    f.until(lambda: f.approvals("merge"), "the merge gate")
    flow._check_and_review = checks_only  # the answer of the builder is not followed up: the review is started here
    _reject_next(f, tid)
    f.until(lambda: n["builds"] == 2 and f.task(tid)["status"] == "review", "the builder's answer")
    assert f.c.portal.call(flow.start_review, "demo", tid) == {}
    assert f.task(tid)["status"] == "stuck" and n["reviews"] == 1


def test_a_send_back_left_by_a_restart_keeps_the_limit(build_flow):
    f = build_flow
    tid, _ = _start(f, changes_each_time=True)
    flow = f.c.app.state.flow
    _reject_next(f, tid)
    _reject_next(f, tid)
    f.until(lambda: f.approvals("merge"), "the third merge gate")
    later, flow._later = flow._later, lambda *a, **k: None  # the server ends before it acts on the decision
    _reject_next(f, tid)
    flow._later = later
    f.c.portal.call(flow._finish_send_back, "demo", tid)
    assert f.task(tid)["status"] == "stuck"


def _main_moves_while_the_builder_answers(f, n: dict, changes_after: int = 0) -> None:
    """main gets a commit while the builder answers the first rejection; from build `changes_after` it commits again."""
    build = f.script.on["backend-dev"]

    async def builder(client, text, tools):
        if n["builds"] == 1:
            commit_in(f.repo, {"other.py": "x = 1\n"})
        if changes_after and n["builds"] + 1 >= changes_after:
            commit_in(client.options.cwd, {"add.py": GOOD_ADD + "# after the check\n"})
        await build(client, text, tools)

    f.script.on["backend-dev"] = builder


def test_a_person_rejection_is_not_asked_again_when_main_moved(build_flow):
    f = build_flow
    tid, n = _start(f, changes_each_time=False)
    _main_moves_while_the_builder_answers(f, n)
    _reject_next(f, tid, "human")
    f.until(lambda: f.task(tid)["status"] == "stuck" or len(_merge_gates(f, tid)) > 1, "stuck or a second gate")
    assert f.task(tid)["status"] == "stuck" and len(_merge_gates(f, tid)) == 1


def test_a_commit_after_the_merge_was_asked_again_is_reviewed(build_flow):
    f = build_flow
    tid, n = _start(f, changes_each_time=False)
    flow = f.c.app.state.flow
    _main_moves_while_the_builder_answers(f, n, changes_after=3)
    f.until(lambda: f.approvals("merge"), "the merge gate")
    failed: list = []
    request = flow.request_merge

    def clash(c, pid, task, **kw):
        if not failed:  # the merge check of the asked-again merge fails once
            failed.append(task)
            raise GateError(409, "MERGE_HYGIENE", f"task {task}: something the builder can fix")
        return request(c, pid, task, **kw)

    flow.request_merge = clash
    _lead_rejects(f, f.approvals("merge")[0]["id"])
    f.until(lambda: f.approvals("merge"), "a gate on the new commit")
    assert n["builds"] == 3 and n["reviews"] == 2
    assert f.sql("SELECT 1 FROM audit_event WHERE action = ?", retry.ASKED_AGAIN)  # this way was taken
