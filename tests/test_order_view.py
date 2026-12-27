"""What the order page reads: the open tasks top first, each with its state and why it cannot start yet."""

import json

from moshpit.gates import tasks
from tests.test_task_order_move import move, planned, tid  # noqa: F401  (planned is a fixture)


def read(f):
    r = f.get("/roadmap/order")
    assert r.status_code == 200, r.text
    return r.json()


def rows(f):
    ids = {r["id"]: r["title"] for r in f.sql("SELECT id, title FROM task")}
    return {ids[t["id"]]: t for t in read(f)["tasks"]}


def set_status(f, title, status):
    with f.c.app.state.flow.conn() as c:
        c.execute("UPDATE task SET status = ? WHERE title = ?", (status, title))
        c.commit()


def test_the_rows_stand_in_the_order_with_their_functionality_and_milestone(planned):
    assert move(planned, "page", "runbook").status_code == 200
    body = read(planned)
    assert body["version"] == 1
    assert [t["id"] for t in body["tasks"]] == [tid(planned, t) for t in ("page", "runbook", "add", "hint", "index")]
    assert [t["place"] for t in body["tasks"]] == [1, 2, 3, 4, 5]
    hint = rows(planned)["hint"]
    assert (hint["title"], hint["functionality"], hint["milestone"], hint["lane"]) == ("hint", "Hints", "Build", "next")


def test_a_task_that_waits_names_the_tasks_it_waits_for(planned):
    got = rows(planned)
    assert (got["add"]["state"], got["add"]["why"]) == ("waiting", f"waits for {tid(planned, 'runbook')}")
    assert got["index"]["why"] == f"waits for {tid(planned, 'page')}"


def test_running_review_and_done_tasks(planned):
    set_status(planned, "runbook", "building")
    set_status(planned, "page", "review")
    set_status(planned, "hint", "done")
    got = rows(planned)
    assert (got["runbook"]["state"], got["runbook"]["running"]) == ("being built", True)
    assert (got["page"]["state"], got["page"]["running"]) == ("review", True)
    assert "hint" not in got and got["add"]["running"] is False


def test_a_task_that_waits_for_its_spec_says_so(planned):
    set_status(planned, "page", "spec")
    with planned.c.app.state.flow.conn() as c:
        c.execute("UPDATE approval SET status = 'open' WHERE gate = 'spec' AND task_id = ?",
                  (c.execute("SELECT id FROM task WHERE title = 'page'").fetchone()[0],))
        c.commit()
    assert (rows(planned)["page"]["state"], rows(planned)["page"]["why"]) == ("waiting", "its spec waits for approval")


def test_every_task_that_a_spec_gate_holds_says_so(planned):
    set_status(planned, "page", "spec")
    set_status(planned, "index", "spec")
    with planned.c.app.state.flow.conn() as c:  # one changed spec: one gate, whose task_id is the first task only
        ids = [c.execute("SELECT id FROM task WHERE title = ?", (t,)).fetchone()[0] for t in ("page", "index")]
        c.execute("UPDATE approval SET status = 'open', payload = ? WHERE gate = 'spec' AND task_id = ?",
                  (json.dumps({"held_tasks": ids}), ids[0]))
        c.execute("UPDATE approval SET status = 'approved' WHERE gate = 'spec' AND task_id = ?", (ids[1],))
        c.commit()
    assert rows(planned)["index"]["why"] == rows(planned)["page"]["why"] == "its spec waits for approval"


def test_tasks_in_a_loop_say_that_they_cannot_start(planned):
    with planned.c.app.state.flow.conn() as c:
        c.execute("UPDATE roadmap_item SET after_items = '[\"R-2\"]' WHERE id = 'R-1'")
        c.commit()
    got = rows(planned)
    assert got["add"]["why"] == got["runbook"]["why"] == "in a loop, cannot start"
    assert got["add"]["state"] == "waiting"


def test_a_stuck_task_says_what_it_got_stuck_on(planned):
    set_status(planned, "page", "building")
    with planned.c.app.state.flow.conn() as c:
        pid_tid = c.execute("SELECT id FROM task WHERE title = 'page'").fetchone()[0]
        tasks.apply_transition(c, "demo", pid_tid, "stuck", actor_type="moshpit", actor_id="moshpit",
                               note="the builder asked a question")
        c.commit()
    assert (rows(planned)["page"]["state"], rows(planned)["page"]["why"]) == ("stuck", "the builder asked a question")
