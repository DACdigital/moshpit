"""A loop of `after` links would hold its items for ever, so both writers refuse it: the plan and "set after"."""

import pytest

from tests.test_flow import build_flow, flow  # noqa: F401  (fixtures)
from tests.test_plan_coverage import tasks_of, write


def item(iid, after=None):
    return {"id": iid, "title": f"Item {iid}", "spec": "1. It works.", **({"after": after} if after else {}),
            "tasks": [{"title": f"Build {iid}", "owns": [f"{iid}.py"]}]}


def phase(mid, items, after=None):
    return {"id": mid, "name": mid, "items": items, **({"after": after} if after else {})}


LOOPS = {
    "direct": [phase("M0", [item("R-1", ["R-2"]), item("R-2", ["R-1"])])],
    "through-a-third": [phase("M0", [item("R-1", ["R-3"]), item("R-2", ["R-1"]), item("R-3", ["R-2"])])],
    "through-a-phase": [phase("M0", [item("R-1", ["R-2"])]), phase("M1", [item("R-2")], after=["R-1"])],
    "two-phases": [phase("M0", [item("R-1")], after=["R-2"]), phase("M1", [item("R-2")], after=["R-1"])],
}


@pytest.mark.parametrize("phases", LOOPS.values(), ids=LOOPS.keys())
def test_a_plan_with_a_loop_is_refused(build_flow, phases):
    out = write(build_flow, [{"milestones": phases}])
    assert out[0].startswith("ERROR") and "R-1 waits for" in out[0] and "could ever start" in out[0]
    assert tasks_of(build_flow) == {}


@pytest.fixture
def planned(build_api):
    client, f = build_api()
    with client:
        f.plan_and_approve_specs({"milestones": [phase("M0", [item("R-1"), item("R-2", ["R-1"])]),
                                                 phase("M1", [item("R-3")], after=["R-2"]),
                                                 phase("M2", [item("R-4")])]})
        yield f


def put_after(f, kind, target, after):
    return f.c.put(f"/v1/projects/demo/roadmap/{kind}/{target}/after", json={"after": after})


def afters(f):
    ms = f.get("/roadmap").json()["milestones"]
    return {m["id"]: m["after"] for m in ms} | {i["id"]: i["after"] for m in ms for i in m["items"]}


@pytest.mark.parametrize("kind,target,after,path", [
    ("item", "R-1", ["R-2"], "R-1 waits for R-2, which waits for R-1"),
    ("item", "R-1", ["R-4", "R-3"], "R-1 waits for R-3, which waits for R-2, which waits for R-1"),
    ("milestone", "M0", ["R-3"], "R-1 waits for R-3, which waits for R-2, which waits for R-1"),
], ids=["item-direct", "item-through-a-phase", "phase"])
def test_set_after_refuses_a_loop_and_changes_nothing(planned, kind, target, after, path):
    before, head = afters(planned), planned.git("rev-parse", "HEAD")
    r = put_after(planned, kind, target, after)
    assert r.status_code == 422 and r.json()["error"]["code"] == "AFTER_LOOP", r.text
    assert path in r.json()["error"]["message"]
    assert afters(planned) == before and planned.git("rev-parse", "HEAD") == head


def test_set_after_of_an_item_that_a_plan_removes_at_the_same_moment_is_404(planned, monkeypatch):
    from moshpit import db

    real = db.begin_write

    def plan_lands_first(conn):
        with planned.c.app.state.flow.conn() as c:
            c.execute("DELETE FROM roadmap_item WHERE project_id = 'demo' AND id = 'R-4'")
            c.commit()
        real(conn)
    monkeypatch.setattr(db, "begin_write", plan_lands_first)
    r = put_after(planned, "item", "R-4", ["R-1"])
    assert r.status_code == 404 and r.json()["error"]["code"] == "NOT_FOUND", r.text


def test_a_loop_that_is_already_there_does_not_block_other_changes(planned):
    """Projects planned before the check can hold a loop: they can still change other holds and remove the loop."""
    flow = planned.c.app.state.flow
    with flow.conn() as c:
        c.execute("UPDATE roadmap_item SET after_items = '[\"R-2\"]' WHERE project_id = 'demo' AND id = 'R-1'")
        c.commit()
    for target, after in (("R-4", ["R-1"]), ("R-1", ["R-2", "R-4"])):
        r = put_after(planned, "item", target, after)
        assert r.status_code == (200 if target == "R-4" else 422), r.text  # the second one closes a new loop via R-4
    planned.ok(put_after(planned, "item", "R-1", ["R-2"]))  # keeping the old link adds no loop
    planned.ok(put_after(planned, "item", "R-1", []))
    assert afters(planned)["R-1"] == []
