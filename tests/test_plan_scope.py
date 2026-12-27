"""What a plan write may change: a finished milestone is closed to every plan, and a scoped plan changes only what its
scope names. moshpit keeps the rest."""

import copy
from pathlib import Path

import pytest

from moshpit.events import EventBus
from moshpit.flow import plan
from moshpit.flow.plan_scope import Scope
from moshpit.gates.errors import GateError
from tests.test_advisor import build  # noqa: F401  (fixture)
from tests.test_flow import build_flow, plan_db  # noqa: F401  (fixtures)
from tests.test_replan_guard import begin


def item(iid, owns=None, **more):
    return {"id": iid, "title": f"Title {iid}", "spec": f"1. {iid} works.",
            "tasks": [{"title": f"Build {iid}", "owns": [owns or f"{iid}.py"]}], **more}


def roadmap(*milestones):
    return {"milestones": [{"id": m, "name": f"Name {m}", "items": list(items)} for m, *items in milestones]}


BASE = roadmap(("M1", item("R-1")), ("M2", item("R-2"), item("R-3")))


def write(db, doc, scope=None):
    conn, project = db
    try:
        return plan.write_plan(conn, EventBus(), project, copy.deepcopy(doc), agent_id=None, scope=scope)
    finally:
        conn.rollback()  # a refused write leaves its transaction open; a written one has committed


def refused(db, doc, code, scope=None):
    before = state(db)
    with pytest.raises(GateError) as e:
        write(db, doc, scope)
    assert e.value.code == code, e.value.message
    assert state(db) == before
    return e.value.message


def state(db):
    conn, _ = db
    return [[tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY rowid")]
            for t in ("milestone", "roadmap_item", "spec", "task", "approval")]


def set_status(db, item_id, status):
    conn, _ = db
    conn.execute("UPDATE task SET status = ? WHERE item_id = ?", (status, item_id))
    conn.commit()


def items(db):
    conn, project = db
    return {i["id"]: (m["id"], i) for m in plan.get_roadmap(conn, project["id"])["milestones"] for i in m["items"]}


@pytest.fixture
def finished(plan_db):  # noqa: F811
    """M1 is finished, M2 is not."""
    write(plan_db, BASE)
    set_status(plan_db, "R-1", "done")
    return plan_db


def changed(doc, m, i=None, **fields):
    out = copy.deepcopy(doc)
    target = out["milestones"][m] if i is None else out["milestones"][m]["items"][i]
    target.update(fields)
    return out


def only(*milestones):
    return roadmap(*milestones)


def test_a_finished_milestone_left_out_is_kept(finished):
    doc = {"milestones": BASE["milestones"][1:]}
    out = write(finished, doc)
    assert out["tasks"] == [] and out["specs_changed"] == []
    assert [*items(finished)] == ["R-1", "R-2", "R-3"] and items(finished)["R-1"][1]["status"] == "done"


def test_a_finished_milestone_sent_unchanged_is_accepted(finished):
    assert write(finished, BASE)["specs_changed"] == []


@pytest.mark.parametrize("doc", [
    changed(BASE, 0, 0, title="Other"),
    changed(BASE, 0, 0, spec="1. Something else."),
    changed(BASE, 0, 0, human_done=True),
    changed(BASE, 0, 0, after=["R-2"]),
    changed(BASE, 0, 0, tasks=[{"title": "One more", "owns": ["more.py"]}]),
    changed(BASE, 0, 0, tasks=[{"title": "Build R-1", "owns": ["elsewhere.py"]}]),
    changed(BASE, 0, name="Renamed"),
    changed(BASE, 0, after=["R-2"]),
    changed(BASE, 0, items=[item("R-1"), item("R-9")]),
    only(("M2", item("R-1"), item("R-2"), item("R-3"))),
    {**BASE, "remove": ["R-1"]},
], ids=["title", "spec", "human_done", "after", "new task", "owns", "milestone name", "milestone after", "new item",
        "moved item", "removed"])
def test_no_plan_changes_a_finished_milestone(finished, doc):
    assert "M1" in refused(finished, doc, "MILESTONE_CLOSED")


def test_a_person_marked_item_counts_as_finished_only_once_marked(plan_db):  # noqa: F811
    write(plan_db, changed(BASE, 0, 0, human_done=True))
    set_status(plan_db, "R-1", "done")
    write(plan_db, changed(changed(BASE, 0, 0, human_done=True), 0, name="Still open"))
    plan.mark_item_done(plan_db[0], "demo", "R-1", "measured", actor_id="po")
    refused(plan_db, changed(BASE, 0, 0, human_done=True), "MILESTONE_CLOSED")


def test_the_item_limit_counts_unfinished_milestones_only(plan_db):  # noqa: F811
    old = [item(f"R-{n}") for n in range(1, 61)]
    write(plan_db, roadmap(("M1", *old)))
    for it in old:
        set_status(plan_db, it["id"], "done")
    write(plan_db, roadmap(("M2", *[item(f"N-{n}") for n in range(1, 101)])))
    assert len(items(plan_db)) == 160
    refused(plan_db, roadmap(("M2", *[item(f"N-{n}") for n in range(1, 102)])), "BAD_PLAN")


SCOPE = Scope(items=frozenset({"R-2"}), new_in=frozenset({"M2"}))


def test_a_scoped_plan_sends_only_its_part_and_the_rest_is_kept(finished):
    out = write(finished, only(("M2", item("R-2", title="New title", spec="1. More."))), SCOPE)
    assert out["specs_changed"] == ["R-2"] and out["tasks"] == []
    got = items(finished)
    assert [*got] == ["R-1", "R-2", "R-3"] and got["R-2"][1]["title"] == "New title"
    assert got["R-3"][1]["title"] == "Title R-3" and got["R-3"][1]["spec_status"] == "draft"


def test_a_scoped_plan_adds_and_cuts_inside_its_scope(finished):
    doc = {**only(("M2", item("R-4"))), "remove": ["R-2"]}
    out = write(finished, doc, SCOPE)
    assert [t["item_id"] for t in out["tasks"]] == ["R-4"]
    assert [*items(finished)] == ["R-1", "R-3", "R-4"]


def test_a_scoped_plan_may_fill_a_milestone_that_did_not_exist(finished):
    write(finished, only(("M3", item("R-4"))), Scope(new_in=frozenset({"M3"})))
    assert items(finished)["R-4"][0] == "M3" and len(items(finished)) == 4


@pytest.mark.parametrize("doc", [
    only(("M2", item("R-3", title="Other"))),
    only(("M2", item("R-3", spec="1. Other."))),
    only(("M2", item("R-3", tasks=[{"title": "One more", "owns": ["more.py"]}]))),
    changed(only(("M2", item("R-2"))), 0, name="Renamed"),
    only(("M4", item("R-4"))),
    {**only(("M2", item("R-2"))), "remove": ["R-3"]},
    only(("M2", item("R-2", tasks=[{"title": "Again", "owns": ["again.py"], "replaces": ["T-3"]}]))),
], ids=["title", "spec", "new task", "milestone name", "new milestone", "removed", "replaces a task outside"])
def test_a_scoped_plan_changes_nothing_else(finished, doc):
    refused(finished, doc, "OUT_OF_SCOPE", SCOPE)


def test_a_scoped_plan_adds_no_empty_milestone(finished):
    refused(finished, only(("M4",)), "OUT_OF_SCOPE", SCOPE)


def test_an_item_of_the_scope_does_not_move_into_a_finished_milestone(finished):
    refused(finished, only(("M1", item("R-2"))), "MILESTONE_CLOSED", SCOPE)


def test_a_new_item_goes_only_where_the_scope_says(finished):
    refused(finished, only(("M2", item("R-4"))), "OUT_OF_SCOPE", Scope(items=SCOPE.items))


def test_an_id_used_elsewhere_is_not_a_new_item(finished):
    doc = only(("M2", item("R-3", title="A new one")))
    refused(finished, doc, "OUT_OF_SCOPE", Scope(new_in=frozenset({"M2"})))


@pytest.mark.parametrize("scope", [None, SCOPE], ids=["wide", "scoped"])
def test_an_id_that_is_not_text_is_refused_not_a_crash(finished, scope):
    doc = only(("M2", item("R-2")))
    doc["milestones"][0]["id"] = ["M2"]
    refused(finished, doc, "BAD_PLAN" if scope is None else "OUT_OF_SCOPE", scope)


@pytest.mark.parametrize("milestones", [None, "M2", 3, ["M2"]], ids=["none", "text", "number", "not objects"])
def test_milestones_of_the_wrong_shape_are_refused_not_a_crash(finished, milestones):
    refused(finished, {"milestones": milestones}, "BAD_PLAN", SCOPE)


def test_an_item_that_is_not_an_object_is_refused(finished):
    refused(finished, only(("M2", "R-2")), "BAD_PLAN", SCOPE)


def test_kept_work_sent_with_owns_that_is_not_a_list_is_refused(finished):
    doc = only(("M2", item("R-3", tasks=[{"title": "Build R-3", "owns": 3}])))
    refused(finished, doc, "OUT_OF_SCOPE", SCOPE)


def test_an_id_sent_twice_is_refused(finished):
    refused(finished, only(("M2", item("R-2"), item("R-2"))), "BAD_PLAN", SCOPE)


@pytest.mark.parametrize("status", ["building", "review"])
@pytest.mark.parametrize("scope", [None, SCOPE], ids=["wide", "scoped"])
def test_an_item_with_running_work_is_not_changed_or_cut(finished, scope, status):
    set_status(finished, "R-2", status)
    refused(finished, changed(BASE, 1, 0, spec="1. Other.") if scope is None else only(("M2", item("R-2", spec="1. No."))),
            "TASK_ACTIVE", scope)
    without = only(("M1", item("R-1")), ("M2", item("R-3"))) if scope is None else only(("M2",))
    refused(finished, {**without, "remove": ["R-2"]}, "TASK_ACTIVE", scope)
    write(finished, BASE if scope is None else only(("M2", item("R-2"))), scope)  # unchanged is fine


def test_a_new_task_waits_for_open_work_of_a_kept_item(finished):
    scope = Scope(new_in=frozenset({"M2"}))
    message = refused(finished, only(("M2", item("R-4", owns="R-3.py"))), "OWNERS_CLASH", scope)
    assert "R-3" in message
    write(finished, only(("M2", item("R-4", owns="R-3.py", after=["R-3"]))), scope)


def test_done_work_of_a_kept_item_holds_nothing(finished):
    write(finished, only(("M2", item("R-4", owns="R-1.py"))), Scope(new_in=frozenset({"M2"})))


def test_nobody_writes_the_plan_when_no_planner_runs(build_flow):
    flow = build_flow.c.app.state.flow
    with flow.conn() as c:
        assert flow.plan_writer(c, "demo") is None


def test_a_running_planner_is_the_plan_writer(build_flow):
    f = build_flow
    seen = {}

    async def planner(client, text, tools):
        flow = f.c.app.state.flow
        with flow.conn() as c:
            seen["writer"] = flow.plan_writer(c, "demo")
        await tools.done("nothing to plan", [])

    f.script.on["planner"] = planner
    f.c.portal.call(f.c.app.state.flow.start_planning, "demo")
    f.until(lambda: seen, "the planner's turn")
    assert seen["writer"]["agent_id"] and seen["writer"]["proposal"] is None


def test_a_replan_is_the_plan_writer_and_names_its_proposal(build):
    r = begin(build)
    flow = build.c.app.state.flow
    with flow.conn() as c:
        writer = flow.plan_writer(c, "demo")
    r.release()
    assert writer["proposal"] == r.aid and writer["agent_id"]


def two_task_item(covers=("1", "2")):
    """R-2 with two tasks, A on a.py and B on b.py."""
    return {"id": "R-2", "title": "Title R-2", "spec": "1. a works.\n2. b works.",
            "tasks": [{"title": "A", "owns": ["a.py"], "covers": covers[0]},
                      {"title": "B", "owns": ["b.py"], "covers": covers[1]}]}


def task_id(db, title):
    return db[0].execute("SELECT id FROM task WHERE title = ?", (title,)).fetchone()[0]


def set_task(db, title, **fields):
    conn, _ = db
    for name, value in fields.items():
        conn.execute(f"UPDATE task SET {name} = ? WHERE title = ?", (value, title))
    conn.commit()


@pytest.fixture
def running(plan_db):  # noqa: F811
    """M1 is finished by a person's mark while its task is still open; in M2, task A of R-2 is being built."""
    write(plan_db, roadmap(("M1", item("R-1", human_done=True)), ("M2", two_task_item(), item("R-3"))))
    plan.mark_item_done(plan_db[0], "demo", "R-1", "measured", actor_id="po")
    set_task(plan_db, "A", status="building")
    set_task(plan_db, "B", status="ready")
    return plan_db


def replacing(db, title, iid="R-4"):
    new = {"title": "Again", "owns": ["again.py"], "replaces": [task_id(db, title)]}
    return item(iid, tasks=[new])


@pytest.mark.parametrize("scoped", [False, True], ids=["wide", "scoped"])
@pytest.mark.parametrize("target, code", [("B", "TASK_ACTIVE"), ("Build R-1", "MILESTONE_CLOSED")],
                         ids=["an item with running work", "a finished milestone"])
def test_replaces_cannot_reach_what_the_plan_may_not_change(running, scoped, target, code):
    scope = Scope(items=frozenset({"R-1", "R-2"}), new_in=frozenset({"M2"})) if scoped else None
    new = replacing(running, target)
    doc = only(("M2", new)) if scoped else roadmap(("M1", item("R-1", human_done=True)),
                                                   ("M2", two_task_item(), item("R-3"), new))
    refused(running, doc, code, scope)


@pytest.mark.parametrize("scoped", [False, True], ids=["wide", "scoped"])
def test_a_running_item_sent_without_its_running_task_keeps_it(running, scoped):
    scope = Scope(items=frozenset({"R-2"}), new_in=frozenset({"M2"})) if scoped else None
    short = two_task_item()
    short["tasks"] = [{**short["tasks"][1], "covers": "1-2"}]

    def doc(**after):
        new = item("R-4", owns="a.py", **after)
        return only(("M2", short, new)) if scoped else roadmap(("M1", item("R-1", human_done=True)),
                                                               ("M2", short, item("R-3"), new))
    assert "R-2" in refused(running, doc(), "OWNERS_CLASH", scope)
    write(running, doc(after=["R-2"]), scope)
    yaml_text = Path(running[1]["repo_path"], ".moshpit/roadmap.yaml").read_text()
    assert "title: A\n" in yaml_text


def test_a_refused_change_to_running_work_says_how_to_send_it(running):
    changed_spec = two_task_item()
    changed_spec["spec"] = changed_spec["spec"].replace("\n2", " \n2")  # one trailing space
    message = refused(running, only(("M2", changed_spec)), "TASK_ACTIVE", Scope(items=frozenset({"R-2"})))
    assert ".moshpit/specs/R-2.md" in message and "do not leave it out" in message


def test_the_planner_is_told_to_resend_a_running_item_unchanged(build_flow):
    f = build_flow
    f.c.portal.call(f.c.app.state.flow.start_planning, "demo")
    f.until(lambda: "leave it out, it is kept" in str(f.script.calls), "the planner's prompt")
    assert "do not leave it out" in str(f.script.calls)


def test_the_replan_prompt_says_the_same(build):
    r = begin(build)
    build.until(lambda: "Replan for project" in str(build.script.calls), "the replan prompt")
    calls = str(build.script.calls)
    r.release()
    assert "do not leave it out" in calls[calls.index("Replan for project"):]


def test_two_kept_items_that_share_a_file_do_not_stop_a_plan(finished):
    conn = finished[0]
    conn.execute("""UPDATE task SET owns = '["R-2.py"]' WHERE item_id = 'R-3'""")
    conn.commit()
    write(finished, only(("M2", item("R-4"))), Scope(new_in=frozenset({"M2"})))


def test_a_cancelled_task_of_a_kept_item_leaves_the_roadmap_file(finished):
    set_status(finished, "R-3", "cancelled")
    write(finished, only(("M2", item("R-4"))), Scope(new_in=frozenset({"M2"})))
    yaml_text = Path(finished[1]["repo_path"], ".moshpit/roadmap.yaml").read_text()
    assert "Build R-2" in yaml_text and "Build R-3" not in yaml_text
