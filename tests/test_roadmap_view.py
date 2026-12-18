"""Roadmap view: phases in order (Now, Next, Later), priority inside each, dependencies, progress without hours."""

import pytest

PLAN = {"milestones": [
    {"id": "M0", "name": "Proof", "items": [
        {"id": "R-1", "title": "Measure it", "human_done": True, "spec": "1. A runbook exists.",
         "tasks": [{"title": "Write runbook", "owns": ["runbook.md"]}]},
        {"id": "R-2", "title": "Add function", "after": ["R-1"], "spec": "1. add(1, 2) returns 3.",
         "tasks": [{"title": "Build add", "owns": ["build_add.py"]}]}]},
    {"id": "M1", "name": "Build", "after": ["R-2"], "items": [
        {"id": "R-3", "title": "Hints", "spec": "1. A hint is shown.", "tasks": [{"title": "Hint", "owns": ["hint.py"]}]}]},
    {"id": "M2", "name": "Polish", "items": [
        {"id": "R-4", "title": "Docs", "spec": "1. A page exists.", "tasks": [{"title": "Docs", "owns": ["docs.py"]}]}]},
]}


@pytest.fixture
def planned(build_api):
    client, f = build_api()
    with client:
        f.plan_and_approve_specs(PLAN)
        yield f


def view(f):
    r = f.get("/roadmap/view")
    assert r.status_code == 200, r.text
    return r.json()


def test_phases_come_in_order_with_now_next_later(planned):
    v = view(planned)
    assert [(p["id"], p["lane"]) for p in v["phases"]] == [("M0", "now"), ("M1", "next"), ("M2", "later")]
    assert [p["name"] for p in v["phases"]] == ["Proof", "Build", "Polish"]


def test_items_have_a_priority_that_is_their_sequence(planned):
    items = view(planned)["phases"][0]["items"]
    assert [(i["id"], i["priority"]) for i in items] == [("R-1", 1), ("R-2", 2)]


def test_dependencies_human_steps_and_blockers_are_visible(planned):
    p0, p1 = view(planned)["phases"][:2]
    r2 = p0["items"][1]
    assert {"kind": "item", "ref": "R-1"}.items() <= r2["blocked_by"][0].items()
    assert r2["after"] == ["R-1"]
    assert p0["items"][0]["human_step"] is True and p0["items"][1]["human_step"] is False
    assert p1["after"] == ["R-2"] and p1["blocked_by"][0]["ref"] == "R-2"


def test_progress_comes_from_task_state_and_scenarios_not_hours(planned):
    p0 = view(planned)["phases"][0]
    assert p0["progress"]["tasks_total"] == 2 and p0["progress"]["tasks_done"] == 0 and p0["progress"]["pct"] == 0
    assert set(p0["progress"]) >= {"tasks_done", "tasks_total", "scenarios_pass", "scenarios_total", "pct"}
    assert not any("hour" in k or "date" in k or "due" in k for k in p0["progress"])


def test_the_view_has_no_calendar(planned):
    text = planned.get("/roadmap/view").text
    for word in ("hours", "estimate", "due_date", "deadline", "forecast"):
        assert word not in text


def test_unknown_project_is_404(planned):
    assert planned.c.get("/v1/projects/nope/roadmap/view").status_code == 404
