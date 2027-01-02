"""A merge check that refuses the same commit a second time stops the task with one card. The builder is not started
again on a commit it has not changed."""

import asyncio
import shutil
from pathlib import Path

import pytest

from moshpit import audit
from moshpit.flow import retry
from moshpit.gates.errors import GateError
from tests.flow_env import GOOD_ADD, commit_in
from tests.test_acceptance import acc, scenario_gates  # noqa: F401  (fixture and helper)
from tests.test_flow import PLAN, build_one, manual  # noqa: F401  (fixture and helper)

OLD_TEST = "tests/acceptance/x.py"
NOTE = "outside owns"


def _scripts(f, builds):
    """`builds`: what the builder does on each start, in order; the last one is repeated. Returns the builder's prompts."""
    prompts: list[str] = []

    async def reviewer(client, text, tools):
        cwd = Path(client.options.cwd)
        await tools.review_report("approve", "ok", [{"severity": "advisory", "file": x, "text": NOTE}
                                                    for x in (OLD_TEST,) if (cwd / x).exists()])

    async def planner(client, text, tools):
        await tools.plan_write(PLAN)

    async def builder(client, text, tools):
        prompts.append(text)
        files = builds[min(len(prompts), len(builds)) - 1]
        if files:
            cwd = Path(client.options.cwd)
            (cwd / "tests" / "acceptance").mkdir(parents=True, exist_ok=True)
            commit_in(cwd, files)
        await tools.done("implemented", [])

    f.script.on.update({"reviewer": reviewer, "planner": planner, "backend-dev": builder})
    return prompts


def _build(f):
    """One code task, approved with no test task, assigned: review, then moshpit's own merge request."""
    f.scenarios, f.note = [], "No criteria."
    f.c.app.state.flow.auto_merge_request = True
    f.ok(f.post("/planning/start"), 201)
    ids = f.until(lambda: [a["id"] for a in f.approvals("spec")], "spec gates")
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE spec SET body = 'Context only.' WHERE item_id = 'R-1'")
        c.commit()
    for aid in ids:
        f.ok(f.decide(aid))
    f.ok(f.decide(f.until(lambda: scenario_gates(f), "gate")[0]["id"]))
    f.ok(f.post("/tasks/T-1/assign"), 201)


def _refusals(f):
    return f.sql("SELECT COUNT(*) AS n FROM audit_event WHERE object_id = 'T-1' AND action = 'merge hygiene failed'")[0]["n"]


BLOCKED = {"add.py": GOOD_ADD + "# x\n", OLD_TEST: "assert True\n"}


def test_the_same_refusal_on_the_same_commit_stops_the_task_with_one_card(acc):
    f = acc
    prompts = _scripts(f, [BLOCKED, None])  # sent back, it says done with nothing changed
    _build(f)
    f.wait_task("T-1", "stuck")
    assert (len(prompts), _refusals(f)) == (2, 2)  # the start and one send-back
    assert "sent back to you" in prompts[1] and OLD_TEST in prompts[1]
    card = f.get("/next").json()
    assert card["action"]["retry_task"] == "T-1", card
    said = card["action"]["detail"]
    assert OLD_TEST in said and "task/T-1" in said and "retry the review" in said, said

    # the same commit again: stopped at once, and the builder is not started
    f.ok(f.post("/tasks/T-1/retry-review"))
    f.until(lambda: _refusals(f) == 3, "the third refusal")
    f.wait_task("T-1", "stuck")
    assert len(prompts) == 2

    # the way the card names: change the branch, then retry the review
    wt = Path(f.task("T-1")["worktree_path"])
    shutil.rmtree(wt / "tests" / "acceptance")
    commit_in(wt, {"add.py": GOOD_ADD + "# y\n"})
    f.ok(f.post("/tasks/T-1/retry-review"))
    f.until(lambda: [a for a in f.approvals("merge") if a["task_id"] == "T-1"], "the merge card")
    assert len(prompts) == 2


def test_a_new_commit_that_is_refused_goes_back_to_the_builder_again(acc):
    f = acc
    prompts = _scripts(f, [BLOCKED, {"add.py": GOOD_ADD + "# z\n"}, None])
    _build(f)
    f.wait_task("T-1", "stuck")
    assert (len(prompts), _refusals(f)) == (3, 3)


def _refuse(f, tid, times=1):
    """The same refusal of the merge request, `times` at the same moment."""
    flow = f.c.app.state.flow

    async def go():
        await asyncio.gather(*(flow._merge_refused("demo", tid, GateError(409, "MERGE_HYGIENE", "refused"))
                               for _ in range(times)))
    f.c.portal.call(go)


def _sent_back(f, tid):
    return f.sql("SELECT COUNT(*) AS n FROM audit_event WHERE object_id = ? AND action = ?", tid, retry.REFUSED_BACK)[0]["n"]


def test_two_refusals_of_the_same_moment_send_the_task_back_once(manual):
    f = manual
    tid = build_one(f)[0]
    _refuse(f, tid, times=2)
    assert _sent_back(f, tid) == 1
    assert f.task(tid)["status"] != "stuck"


def test_a_send_back_that_fails_to_be_stored_does_not_count(manual, monkeypatch):
    f = manual
    tid = build_one(f)[0]
    record = audit.record

    def failing(c, pid, action, *args, **kw):
        if action == retry.REFUSED_BACK:
            raise OSError("disk full")
        return record(c, pid, action, *args, **kw)
    monkeypatch.setattr(audit, "record", failing)
    with pytest.raises(OSError):
        _refuse(f, tid)
    assert (f.task(tid)["status"], _sent_back(f, tid)) == ("review", 0)
    monkeypatch.setattr(audit, "record", record)
    _refuse(f, tid)  # the builder still gets its one send-back
    assert _sent_back(f, tid) == 1 and f.task(tid)["status"] != "stuck"


@pytest.mark.parametrize("main_has", [{"add.py": "def add(a, b):\n    return b + a\n"}], ids=["conflict"])
def test_a_merge_check_that_fails_twice_on_the_same_commit_stops_too(acc, main_has):
    """The other refusal a send-back follows: the check of the branch on main."""
    f = acc
    prompts = _scripts(f, [{"add.py": GOOD_ADD + "# x\n"}, None])
    async def builder_then_main_moves(client, text, tools, inner=f.script.on["backend-dev"]):
        if not prompts:
            commit_in(f.repo, main_has, "main moved")
        await inner(client, text, tools)
    f.script.on["backend-dev"] = builder_then_main_moves
    _build(f)
    f.wait_task("T-1", "stuck")
    assert len(prompts) == 2
    assert f.sql("SELECT COUNT(*) AS n FROM audit_event WHERE object_id = 'T-1' AND action = 'merge check failed'")[0]["n"] == 2
