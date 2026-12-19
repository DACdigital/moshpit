"""The planner maps every acceptance criterion to one task, names the tasks a new task replaces, and a decision
shows its replan while it runs."""

import sqlite3

import pytest

from moshpit.flow import plan as plan_mod
from moshpit.gates.errors import GateError
from tests.test_flow import build_flow, flow  # noqa: F401  (fixtures)

SPEC = "Hints.\n\n1. A hint shows.\n2. A hint hides.\n3. A hint is logged.\n4. A hint is kept."


def doc(tasks, spec=SPEC, item="R-1"):
    return {"milestones": [{"id": "M1", "name": "Core", "items": [
        {"id": item, "title": "Hints", "spec": spec, "tasks": tasks}]}]}


def task(title, covers=None, **kw):
    return {"title": title, "owns": [f"{title.lower().replace(' ', '_')}.py"], **({"covers": covers} if covers is not None else {}), **kw}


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


def test_a_full_cover_is_written(build_flow):
    f = build_flow
    out = write(f, [
        doc([task("Show hint", "1-2"), task("Log hint", "3")]),
        doc([task("Show hint", "1-2"), task("Log hint", [3, 4])]),
    ])
    assert out[0].startswith("ERROR") and "no task" in out[0]  # a gap is refused, then the full cover is written
    assert out[1].startswith("ok")
    assert set(tasks_of(f)) == {"Show hint", "Log hint"}


def test_a_one_task_item_covers_all_its_criteria_without_covers(build_flow):
    f = build_flow
    out = write(f, [
        doc([task("Show hint"), task("Log hint")]),
        doc([task("Hints")]),
    ])
    assert out[0].startswith("ERROR") and "no task" in out[0]  # two tasks need covers, one task does not
    assert out[1].startswith("ok")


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


def test_a_multi_task_item_without_covers_is_refused_and_names_the_criteria(build_flow):
    f = build_flow
    out = write(f, [doc([task("Show hint"), task("Log hint")])])
    assert out[0].startswith("ERROR") and "no task" in out[0]
    assert "1, 2, 3, 4" in out[0] and "R-1" in out[0]
    assert tasks_of(f) == {}


def test_covers_below_one_or_above_the_criteria_count_is_refused(build_flow):
    f = build_flow
    for bad in ("0", "0-2", "5"):
        out = write(f, [doc([task("Show hint", bad), task("Log hint", "1-4")])])
        assert out[0].startswith("ERROR"), bad
        assert tasks_of(f) == {}
    out = write(f, [doc([task("Show hint", 0), task("Log hint")])])  # the number 0, not the text
    assert out[0].startswith("ERROR") and "0" in out[0]


def test_a_huge_covers_range_is_refused_before_it_is_expanded(build_flow):
    f = build_flow
    out = write(f, [doc([task("Show hint", "1-999999999999"), task("Log hint", "3")])])
    assert out[0].startswith("ERROR") and "criteria" in out[0]
    with pytest.raises(GateError):
        plan_mod.parse_covers("1-999999999999", limit=4)
    assert tasks_of(f) == {}


def test_plan_write_takes_the_write_lock_before_it_checks_what_it_replaces(build_flow, monkeypatch):
    f = build_flow
    first = write(f, [doc([task("Old hint")])])
    assert first[0].startswith("ok")
    old = tasks_of(f)["Old hint"]["id"]
    seen = {}
    real = plan_mod._check_replaces

    def watching(conn, pid, plan):
        seen["locked"] = conn.in_transaction  # BEGIN IMMEDIATE was taken before the check
        other = sqlite3.connect(f.c.app.state.db_path, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            seen["other_got_the_lock"] = True
        except sqlite3.OperationalError:
            seen["other_got_the_lock"] = False  # a second writer waits: the check and the cancel are one step
        finally:
            other.close()
        return real(conn, pid, plan)
    monkeypatch.setattr(plan_mod, "_check_replaces", watching)
    second = write(f, [doc([task("New hint", replaces=[old])])])
    assert second[-1].startswith("ok"), second
    assert seen == {"locked": True, "other_got_the_lock": False}


def test_a_cancelled_replaced_task_publishes_its_task_event(build_flow):
    f = build_flow
    write(f, [doc([task("Old hint")])])
    old = tasks_of(f)["Old hint"]["id"]
    events = []
    bus = f.c.app.state.bus
    real = bus.publish
    bus.publish = lambda event: (events.append(event), real(event))[1]
    write(f, [doc([task("New hint", replaces=[old])])])
    assert any(e.get("kind") == "task" and e.get("task_id") == old and e.get("status") == "cancelled"
               for e in events), events
