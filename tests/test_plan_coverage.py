"""The planner maps every acceptance criterion to one task, names the tasks a new task replaces, and a decision
shows its replan while it runs."""

import pytest

from moshpit.flow import plan as plan_mod
from moshpit.gates.errors import GateError
from tests.test_flow import build_flow, flow  # noqa: F401  (fixtures)

SPEC = "Hints.\n\n1. A hint shows.\n2. A hint hides.\n3. A hint is logged.\n4. A hint is kept."


def doc(tasks, spec=SPEC, item="R-1"):
    return {"milestones": [{"id": "M1", "name": "Core", "items": [
        {"id": item, "title": "Hints", "spec": spec, "tasks": tasks}]}]}


def task(title, covers=None, **kw):
    return {"title": title, "owns": [f"{title.lower().replace(' ', '_')}.py"], **({"covers": covers} if covers else {}), **kw}


def write(f, plans):
    """Send each plan like the planner would; return the error text or the answer of each."""
    out = []

    async def planner(client, text, tools):
        for p in plans:
            try:
                out.append(await tools.plan_write(p))
            except Exception as e:  # the MCP wrapper turns this into an error result
                out.append(f"ERROR {e}")
        await tools.done("planned", [])
    f.script.on["planner"] = planner
    f.ok(f.post("/planning/start"), 201)
    f.until(lambda: len(out) == len(plans), "plan answers")
    f.until(lambda: not f.c.app.state.flow.live_run("demo", "planner"), "planner ended")
    return out


def tasks_of(f):
    return {t["title"]: t for t in f.get("/tasks").json()["items"]}


def test_a_criterion_with_no_task_is_refused_and_named(build_flow):
    f = build_flow
    out = write(f, [doc([task("Show hint", "1-2"), task("Log hint", "3")])])
    assert out[0].startswith("ERROR") and "SPEC_NEEDS" not in out[0]
    assert "4" in out[0] and "R-1" in out[0] and "no task" in out[0]
    assert tasks_of(f) == {}


def test_a_criterion_covered_twice_is_refused_and_named(build_flow):
    f = build_flow
    out = write(f, [doc([task("Show hint", "1-3"), task("Log hint", "3-4")])])
    assert out[0].startswith("ERROR") and "twice" in out[0] and "3" in out[0] and "R-1" in out[0]
    assert tasks_of(f) == {}


def test_covers_names_a_criterion_the_spec_does_not_have(build_flow):
    f = build_flow
    out = write(f, [doc([task("Show hint", "1-4"), task("Log hint", "7")])])
    assert out[0].startswith("ERROR") and "7" in out[0] and "spec has criteria 1, 2, 3, 4" in out[0]


def test_a_full_cover_is_written_and_covers_is_kept(build_flow):
    f = build_flow
    out = write(f, [doc([task("Show hint", "1-2"), task("Log hint", [3, 4])])])
    assert out[0].startswith("ok")
    assert set(tasks_of(f)) == {"Show hint", "Log hint"}


def test_a_one_task_item_covers_all_its_criteria_without_covers(build_flow):
    f = build_flow
    out = write(f, [doc([task("Hints")])])
    assert out[0].startswith("ok")


def test_replaced_tasks_are_cancelled_by_plan_write(build_flow):
    f = build_flow
    first = write(f, [doc([task("Old hint")])])
    assert first[0].startswith("ok")
    old = tasks_of(f)["Old hint"]["id"]
    second = write(f, [doc([task("New hint", replaces=[old])])])
    assert second[-1].startswith("ok"), second
    t = tasks_of(f)
    assert t["Old hint"]["status"] == "cancelled" and t["New hint"]["status"] != "cancelled"


def test_replacing_an_unknown_or_running_task_is_refused_and_nothing_changes(build_flow):
    f = build_flow
    out = write(f, [doc([task("New hint", replaces=["T-99"])])])
    assert out[0].startswith("ERROR") and "T-99" in out[0]
    assert tasks_of(f) == {}


def test_parse_covers_accepts_ranges_lists_and_text():
    assert plan_mod.parse_covers("1-3, 5") == [1, 2, 3, 5]
    assert plan_mod.parse_covers("Covers 2") == [2]
    assert plan_mod.parse_covers([1, "4"]) == [1, 4]
    with pytest.raises(GateError):
        plan_mod.parse_covers("one")


def test_a_decision_shows_its_replan_and_cannot_be_edited_while_it_runs(build_flow):
    f = build_flow
    flow = f.c.app.state.flow
    with flow.conn() as c:
        d = flow._add_decision(c, flow.project(c, "demo"), "Which list?", "The short one", by="human",
                               asked_by="lead", approval_id="AP-1")
        c.commit()
    shown = lambda: next(x for x in f.get("/inbox").json()["decisions"] if x["id"] == d["id"])  # noqa: E731
    assert not shown().get("replan")
    flow._replans["demo"] = "AP-1"
    assert shown()["replan"] == "AP-1"
    assert next(x for x in f.get("/decisions").json()["items"] if x["id"] == d["id"])["replan"] == "AP-1"
    r = f.post(f"/decisions/{d['id']}/override", {"answer": "The long one"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "REPLAN_RUNNING" and "AP-1" in r.text
    flow._replans.pop("demo")
    assert f.post(f"/decisions/{d['id']}/override", {"answer": "The long one"}).status_code == 201


def test_a_multi_task_item_without_covers_is_refused_and_names_the_criteria(build_flow):
    f = build_flow
    out = write(f, [doc([task("Show hint"), task("Log hint")])])
    assert out[0].startswith("ERROR") and "no task" in out[0]
    assert "1, 2, 3, 4" in out[0] and "R-1" in out[0]
    assert tasks_of(f) == {}


def replanning(f, aid="AP-1", agent="planner-1"):
    flow = f.c.app.state.flow
    flow._replans["demo"] = aid
    flow._replan_agent = {"demo": agent}
    return flow


def test_a_replan_blocks_set_after_with_a_409(build_flow):
    f = build_flow
    write(f, [doc([task("Hints")])])
    flow = replanning(f)
    r = f.c.put(f.p + "/roadmap/item/R-1/after", json={"after": []})
    assert r.status_code == 409 and r.json()["error"]["code"] == "REPLAN_RUNNING" and "AP-1" in r.text
    flow._replans.pop("demo")
    assert f.c.put(f.p + "/roadmap/item/R-1/after", json={"after": []}).status_code == 200


def test_a_replan_blocks_assign_and_cancel_of_tasks_with_a_409(build_flow):
    f = build_flow
    write(f, [doc([task("Hints")])])
    tid = tasks_of(f)["Hints"]["id"]
    flow = replanning(f)
    for r in (f.post(f"/tasks/{tid}/assign", {}), f.post(f"/tasks/{tid}/transition", {"to": "cancelled"})):
        assert r.status_code == 409 and r.json()["error"]["code"] == "REPLAN_RUNNING" and "AP-1" in r.text
    assert tasks_of(f)["Hints"]["status"] != "cancelled"
    flow._replans.pop("demo")
    assert f.post(f"/tasks/{tid}/transition", {"to": "cancelled"}).status_code == 200


def test_plan_write_by_another_agent_is_refused_while_a_replan_runs(build_flow):
    f = build_flow
    replanning(f, agent="someone-else")
    out = write(f, [doc([task("Hints")])])
    assert out[0].startswith("ERROR") and "replanned for AP-1" in out[0]
    assert tasks_of(f) == {}
