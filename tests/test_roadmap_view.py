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


# Reorder -----------------------------------------------------------------------------------

def order(f, **body):
    return f.c.put("/v1/projects/demo/roadmap/order", json=body)


def ids(f, lane=None):
    return [p["id"] for p in view(f)["phases"]]


def test_the_po_moves_a_phase_and_the_move_is_a_decision(planned):
    r = order(planned, kind="milestone", id="M2", position=1, reason="Polish unblocks the pilot")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["decision"].startswith("D-") and body["order"] == ["M2", "M0", "M1"]
    assert ids(planned) == ["M2", "M0", "M1"]
    assert [(p["id"], p["lane"]) for p in view(planned)["phases"]] == [("M2", "now"), ("M0", "next"), ("M1", "later")]
    decisions = planned.get("/decisions").json()
    d = next(d for d in decisions["items"] if d["id"] == body["decision"])
    assert d["kind"] == "reorder" and "Polish unblocks the pilot" in d["context"] and "M2" in d["question"]
    text = (planned.repo / ".moshpit/roadmap.yaml").read_text()
    assert text.index("id: M2") < text.index("id: M0") < text.index("id: M1")
    assert body["decision"] in planned.git("log", "--format=%s", "--", ".moshpit/decisions.md")


def test_the_po_moves_an_item_inside_its_phase(planned):
    r = order(planned, kind="item", id="R-2", position=1, reason="Try the cheap thing first")
    assert r.status_code == 200, r.text
    assert [(i["id"], i["priority"]) for i in view(planned)["phases"][0]["items"]] == [("R-2", 1), ("R-1", 2)]
    assert planned.git("log", "-1", "--format=%s", "--", ".moshpit/roadmap.yaml").startswith("Reorder")


def test_a_move_is_audited_as_human(planned):
    d = order(planned, kind="milestone", id="M1", position=3, reason="later").json()["decision"]
    acts = planned.get("/audit").json()["items"]
    assert any(a["action"] == "reordered roadmap" and a["actor_type"] == "human" and d in json_text(a) for a in acts)


def json_text(a):
    import json
    return json.dumps(a)


@pytest.mark.parametrize("body,code", [
    ({"kind": "milestone", "id": "M9", "position": 1, "reason": "x"}, 404),
    ({"kind": "milestone", "id": "M1", "position": 9, "reason": "x"}, 422),
    ({"kind": "milestone", "id": "M1", "position": 0, "reason": "x"}, 422),
    ({"kind": "milestone", "id": "M1", "position": 1, "reason": "  "}, 422),
    ({"kind": "task", "id": "M1", "position": 1, "reason": "x"}, 422),
])
def test_a_bad_reorder_changes_nothing(planned, body, code):
    assert order(planned, **body).status_code == code
    assert ids(planned) == ["M0", "M1", "M2"]
    assert not any(d["kind"] == "reorder" for d in planned.get("/decisions").json()["items"])


def test_a_move_to_the_same_place_is_refused(planned):
    assert order(planned, kind="milestone", id="M0", position=1, reason="x").status_code == 409


def test_if_the_file_cannot_be_written_nothing_changes(planned, monkeypatch):
    import os
    from moshpit.flow import roadmap_view

    def boom(*a, **k):
        raise OSError("disk full at /home/someone/repo")

    monkeypatch.setattr(roadmap_view.os, "replace", boom)
    before = (planned.repo / ".moshpit/roadmap.yaml").read_text()
    r = order(planned, kind="milestone", id="M2", position=1, reason="x")
    assert r.status_code == 500 and "/home" not in r.text and "disk full" not in r.text
    assert ids(planned) == ["M0", "M1", "M2"]
    assert (planned.repo / ".moshpit/roadmap.yaml").read_text() == before
    assert not any(d["kind"] == "reorder" for d in planned.get("/decisions").json()["items"])
    assert not [f for f in os.listdir(planned.repo / ".moshpit") if f.endswith(".tmp")]


def test_an_unreadable_roadmap_file_is_a_plain_error(planned):
    (planned.repo / ".moshpit/roadmap.yaml").write_bytes(b"\xff\xfe not utf8")
    r = order(planned, kind="milestone", id="M2", position=1, reason="x")
    assert r.status_code == 409 and "/home" not in r.text and ids(planned) == ["M0", "M1", "M2"]


def test_no_agent_or_mcp_path_can_apply_a_reorder():
    """Agents propose; only a person applies, over HTTP."""
    import inspect
    from moshpit import control_mcp
    from moshpit.workers import mcp
    for src in (inspect.getsource(mcp), inspect.getsource(control_mcp)):
        assert "reorder" not in src and "roadmap_order" not in src and "roadmap_view" not in src
