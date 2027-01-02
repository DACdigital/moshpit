"""A task that gets stuck or held after its orders were approved: the writer still gets its work."""


import pytest


from moshpit.flow import merge_hold, retry, scenario_change

from moshpit.gates.errors import GateError


from tests.scenario_change_env import order

from tests.test_acceptance_earlier import two_items  # noqa: F401 - the fixture

from tests.test_scenario_change_merge import writes

from tests.test_stuck_hold import (  # noqa: F401 - the fixtures
    BOTH,
    OWNS,
    adds_a_line,
    both,
    held_setup,
    hold,
    order_item,
    refusal,
    release,
    same,
    set_task,
    status,
    stick,
    stuck,
)



def reviews(f):
    return len(f.get("/tasks/T-2/checks").json()["reviews"])


def reviewed_again(f, before):
    f.until(lambda: reviews(f) > before and f.task("T-2")["status"] == "review"
            and not f.sql("SELECT 1 FROM run WHERE task_id = 'T-2' AND status = 'running'"), "T-2 is reviewed again")


@BOTH
@pytest.mark.parametrize("late", ["stuck", "held"])
def test_a_writer_whose_orders_came_first_is_sent_back_and_reviewed_again(held_setup, repo, monkeypatch, late):
    f = held_setup
    flow = f.c.app.state.flow
    if late == "stuck":
        set_task(f, "T-3", status="backlog")  # not stuck, and nothing takes it for stalled
        hold(f)
    else:
        stick(f, "T-3", retry.VIA)
    for item, path in zip(("R-0", "R-5"), OWNS, strict=True):  # each order has its own file changed
        writes(f, {path: (repo / path).read_text() + "\n# changed\n"})
        before = reviews(f)
        order(f, by="person", item=item, scenarios=same(f, item), source=None, quote=None)
        reviewed_again(f, before)
    assert "Replaced task" not in f.task("T-2")["description"]
    sent = []

    async def back(pid, tid):
        sent.append(tid)

    monkeypatch.setattr(flow, "_tests_for_change", back)
    with flow.conn() as c:
        scenario_change.new_tests(c, flow.project(c, "demo"), "T-1")  # the reviewed tests count now
        if late == "held":
            merge_hold.store(c, "demo", "T-1", "T-3", gate_id=f.gate["id"], by="A-01", note=None)
            c.commit()
    if late == "stuck":
        set_task(f, "T-3", status="review")
        stick(f, "T-3", retry.VIA)
    release(f)
    f.until(lambda: sent, "the writer is sent back")
    assert sent == ["T-2"] and status(f) == "cancelled"
    assert "Replaced task T-3" in f.task("T-2")["description"]
    with flow.conn() as c, pytest.raises(GateError) as e:
        scenario_change.new_tests(c, flow.project(c, "demo"), "T-1")
    assert e.value.code == scenario_change.PENDING
