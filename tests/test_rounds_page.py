"""What the round page and the home card are told, and the person's actions on a milestone round."""

from tests.test_flow import build_flow  # noqa: F401
from tests.test_plan_kept_now import milestone
from tests.test_rounds import CHANGE, round_, started, write  # noqa: F401
from tests.test_rounds_faults import QUESTION, login_expires
from tests.test_rounds_plan import plan_write, planning, signing, stop  # noqa: F401
from tests.test_rounds_sign import card, status
from tests.waiting import until


def code(r):
    return r.json()["error"]["code"]


def view(f):
    return f.ok(f.get("/round"))["round"]


def action(f):
    return f.ok(f.get("/next"))["action"]


def all_built(f):
    with f.service.conn() as c:
        c.execute("UPDATE task SET status = 'done'")
        c.commit()


def working(f, role):
    runs = f.c.app.state.runs
    return [lv for lv in runs.live.values() if lv.agent_id in
            {r["id"] for r in f.sql(f"SELECT id FROM agent WHERE role_id = '{role}'")} and lv.exit_reason != "stopped"]


def test_a_person_starts_the_round_of_a_kept_milestone(signing):
    f = signing
    assert view(f) is None
    f.ok(f.post(f"/roadmap/future/{f.mid}/start"), 201)
    started(f)
    v = view(f)
    assert (v["status"], v["mid"], v["name"], v["features"]) == ("questions", f.mid, "Export", ["CSV file"])
    assert (v["working"], v["stopped"], v["card"]) == ("analyst", None, None)
    assert code(f.post(f"/roadmap/future/{f.mid}/start")) == "ROUND_OPEN"


def test_the_round_to_sign_carries_the_card_and_each_changed_section(signing):
    f = signing
    a = card(f)
    v = view(f)
    assert v["status"] == "sign" and v["card"] == {"id": a["id"], "mode": "human"}
    assert [(c["section"], c["doc"], c["text"]) for c in v["changes"]] == [("scope", "brief", "Phase 2: CSV export.")]
    assert v["delivers"] == CHANGE["delivers"] and v["screens"] is False and v["sections"] > len(v["changes"])
    act = action(f)
    assert (act["title"], act["screen"]) == (f"Sign the change for {f.mid}", "round")


def test_a_stopped_writer_is_named_and_a_person_starts_it_again(signing):
    f = signing
    all_built(f)
    f.ok(f.post(f"/roadmap/future/{f.mid}/start"), 201)
    started(f)
    assert code(f.post("/round/retry")) == "NO_ROUND"
    stop(f, "analyst")
    assert view(f)["stopped"] == "analyst"
    act = action(f)
    assert (act["title"], act["screen"]) == (f"The analyst of {f.mid} stopped", "round")
    f.ok(f.post("/round/retry"))
    until(lambda: len(f.crew.told["analyst"]) == 2, "analyst again")


def test_a_person_drops_a_round_in_its_questions(signing):
    f = signing
    f.ok(f.post(f"/roadmap/future/{f.mid}/start"), 201)
    started(f)
    f.ok(f.post("/round/drop"))
    assert status(f) == "dropped" and view(f) is None
    assert code(f.post("/round/drop")) == "NO_ROUND"


def test_the_home_card_offers_to_start_the_next_kept_milestone(signing):
    f = signing
    all_built(f)
    act = action(f)
    assert (act["do"], act["item"], act["primary"]) == ("start_milestone", f.mid, f"Start {f.mid}")
    assert act["title"].endswith("What is next?") and f"{f.mid} Export is next" in act["detail"]


def test_a_withdrawn_signature_stops_the_writers(signing):
    f = signing
    a = card(f)
    assert working(f, "architect")
    f.ok(f.decide(a["id"], "withdraw"))
    until(lambda: status(f) == "dropped" and not working(f, "architect") and not working(f, "analyst"), "writers stopped")


def test_an_answer_held_for_a_gone_planner_is_tried_again_when_a_run_ends(signing, monkeypatch):
    f = signing
    tools = planning(f)
    f.c.portal.call(tools.ask_batch, [QUESTION])
    stop(f, "planner")
    [q] = f.approvals("stuck")
    with monkeypatch.context() as other:  # another planner writes the plan now
        other.setattr(f.service, "plan_writer", lambda c, pid: {"agent_id": "x", "proposal": None})
        f.ok(f.decide(q["id"], "answer", answer="Only the names."))
        until(lambda: f.sql("SELECT 1 FROM held_step WHERE step = '_tell_asker'"), "the answer is kept")
    assert len(f.planner) == 1
    f.c.portal.call(f.service.go_on_rounds)  # what a run end does
    until(lambda: len(f.planner) == 2, "planner again")
    assert "Only the names." in f.planner[-1]
    plan_write(f, f.tools[-1], milestone(f.mid, name="Export"))
    assert status(f) == "closed"


def test_dropping_a_round_leaves_the_asked_questions_open(signing):
    f = signing
    f.ok(f.post(f"/roadmap/future/{f.mid}/start"), 201)
    tools = started(f)
    f.c.portal.call(tools.ask_batch, [QUESTION])
    f.ok(f.post("/round/drop"))
    assert [a["status"] for a in f.approvals("stuck")] == ["open"]


def test_the_page_says_why_a_role_could_not_start(signing, monkeypatch):
    f = signing
    f.ok(f.post(f"/roadmap/future/{f.mid}/start"), 201)
    started(f)
    stop(f, "analyst")
    assert view(f)["why"] is None  # it was stopped, it did not fail
    login_expires(f, monkeypatch)
    r = f.post("/round/retry")
    said = r.json()["error"]["message"]
    assert code(r) == "START_FAILED" and "could not start: " in said and "look at its run" not in said
    failed = f.sql("SELECT id FROM run WHERE status = 'failed' ORDER BY rowid DESC LIMIT 1")[0]["id"]
    with f.service.conn() as c:  # a round whose noted run is the failed one
        c.execute("UPDATE milestone_round SET analyst_run = ?", (failed,))
        c.commit()
    assert view(f)["why"] and view(f)["why"] in said


def test_the_page_names_the_milestone_the_crew_goes_on_with(signing):
    f = signing
    f.ok(f.post(f"/roadmap/future/{f.mid}/start"), 201)
    started(f)
    assert view(f)["meanwhile"] is None  # nobody works on a task
    [lv] = working(f, "analyst")
    task = f.sql("SELECT t.id, i.milestone_id FROM task t JOIN roadmap_item i ON i.project_id = t.project_id AND i.id ="
                 " t.item_id LIMIT 1")[0]
    with f.service.conn() as c:  # as if that run worked on the task
        c.execute("UPDATE run SET task_id = ? WHERE id = ?", (task["id"], lv.run_id))
        c.commit()
    assert view(f)["meanwhile"] == task["milestone_id"]
