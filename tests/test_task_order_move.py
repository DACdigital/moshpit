"""A person moves a task in the one order: a task never comes to stand above one it waits for."""

import json

import pytest

# "add" waits for "runbook" (its item does), "hint" waits for "add" (its phase does), "page" and "index" share a file.
PLAN = {"milestones": [
    {"id": "M0", "name": "Proof", "items": [
        {"id": "R-1", "title": "Measure it", "spec": "1. A runbook exists.",
         "tasks": [{"title": "runbook", "owns": ["runbook.md"]}]},
        {"id": "R-2", "title": "Add function", "after": ["R-1"], "spec": "1. add(1, 2) returns 3.",
         "tasks": [{"title": "add", "owns": ["add.py"]}]}]},
    {"id": "M1", "name": "Build", "after": ["R-2"], "items": [
        {"id": "R-3", "title": "Hints", "spec": "1. A hint is shown.", "tasks": [{"title": "hint", "owns": ["hint.py"]}]}]},
    {"id": "M2", "name": "Polish", "items": [
        {"id": "R-4", "title": "Docs", "spec": "1. A page exists.\n2. An index lists it.",
         "tasks": [{"title": "page", "owns": ["docs.py"], "covers": "1"},
                   {"title": "index", "owns": ["docs.py"], "covers": "2"}]}]},
]}


@pytest.fixture
def planned(build_api):
    client, f = build_api()
    with client:
        f.plan_and_approve_specs(PLAN)
        yield f


def tid(f, title):
    return f.sql("SELECT id FROM task WHERE title = ?", title)[0]["id"]


def titles(f):
    return [r["title"] for r in f.sql("SELECT title FROM task WHERE status NOT IN ('done', 'cancelled')"
                                      " ORDER BY place IS NULL, place, rowid")]


def move(f, title, before, *, version=0, both=False, reason=""):
    body = {"task": tid(f, title), "before": tid(f, before) if before else None, "version": version, "both": both,
            "reason": reason}
    return f.c.post("/v1/projects/demo/roadmap/order/move", json=body)


def refused(r, code):
    assert r.status_code >= 400 and r.json()["error"]["code"] == code, r.text
    return r.json()["error"]


START = ["runbook", "add", "hint", "page", "index"]


def test_a_move_changes_the_places_and_is_recorded(planned):
    r = move(planned, "page", "runbook", reason="docs first")
    assert r.status_code == 200, r.text
    assert titles(planned) == ["page", "runbook", "add", "hint", "index"]
    assert r.json() == {"order": [tid(planned, t) for t in titles(planned)], "version": 1, "moved": [tid(planned, "page")]}
    row, = planned.sql("SELECT actor_type, object_id, detail FROM audit_event WHERE action = 'moved task'")
    assert row["actor_type"] == "human" and row["object_id"] == tid(planned, "page")
    assert json.loads(row["detail"])["reason"] == "docs first"


def test_a_move_made_from_an_older_order_is_refused_and_says_who_moved(planned):
    assert move(planned, "page", "runbook").status_code == 200
    error = refused(move(planned, "hint", None), "ORDER_CHANGED")
    assert tid(planned, "page") in error["message"] and planned.c.app.state.actor in error["message"]
    assert titles(planned) == ["page", "runbook", "add", "hint", "index"]


def test_a_task_cannot_go_above_one_it_waits_for_unless_both_move(planned):
    error = refused(move(planned, "add", "runbook"), "WAITS_FOR")
    assert error["details"] == [tid(planned, "runbook")] and titles(planned) == START
    assert move(planned, "hint", "page").status_code == 409  # already there
    assert move(planned, "hint", "runbook", both=True).status_code == 409  # all three are already at the top
    assert move(planned, "page", "runbook").status_code == 200
    r = move(planned, "hint", "page", version=1, both=True)
    assert r.status_code == 200, r.text
    assert titles(planned) == ["runbook", "add", "hint", "page", "index"]


def test_a_task_cannot_go_below_one_that_waits_for_it_unless_both_move(planned):
    error = refused(move(planned, "runbook", None), "WAITS_FOR")
    assert error["details"] == [tid(planned, "add"), tid(planned, "hint")] and titles(planned) == START
    r = move(planned, "runbook", None, both=True)
    assert r.status_code == 200, r.text
    assert titles(planned) == ["page", "index", "runbook", "add", "hint"]


def test_a_task_that_shares_a_file_waits_for_the_earlier_one(planned):
    assert refused(move(planned, "index", "page"), "WAITS_FOR")["details"] == [tid(planned, "page")]


def test_waits_inside_a_loop_do_not_hold_a_move(planned):
    with planned.c.app.state.flow.conn() as c:  # a loop from before loops were refused: R-1 and R-2 wait for each other
        c.execute("UPDATE roadmap_item SET after_items = '[\"R-2\"]' WHERE id = 'R-1'")
        c.commit()
    assert move(planned, "add", "runbook").status_code == 200
    assert titles(planned)[:2] == ["add", "runbook"]


@pytest.mark.parametrize("title,before,code", [
    pytest.param("page", "page", "BAD_MOVE", id="before itself"),
    pytest.param("runbook", "add", "NO_CHANGE", id="where it is"),
])
def test_a_move_that_says_nothing_is_refused(planned, title, before, code):
    refused(move(planned, title, before), code)
    assert titles(planned) == START


def test_only_an_open_task_can_be_moved(planned):
    with planned.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET status = 'done' WHERE title = 'page'")
        c.commit()
    refused(move(planned, "page", "runbook"), "NOT_OPEN")
    refused(move(planned, "index", "page"), "NOT_OPEN")


def test_a_move_gives_no_place_to_a_task_below_it_that_has_none(planned):
    with planned.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET place = NULL WHERE title = 'index'")
        c.commit()
    assert move(planned, "page", "runbook").status_code == 200
    assert planned.sql("SELECT place FROM task WHERE title = 'index'") == [{"place": None}]
