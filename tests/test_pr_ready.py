"""moshpit takes a task's pull request out of draft when the task's merge gate opens. `gh`, the agents and the ssh in
front of the server are fake; the app, the mirror and the server repo are real."""

import json

import pytest

from moshpit.flow import forge_flow
from moshpit.integrations import forge as forge_calls
from tests.test_flow import build_flow, build_one  # noqa: F401  (build_flow is a fixture)
from tests.test_forge_pr import FakeGh
from tests.test_open_pr import FORGE, OFF, configure, p  # noqa: F401  (p is a fixture)
from tests.test_post_guard import HOLDS
from tests.test_push_caller import forge, needs_sandbox  # noqa: F401  (forge is a fixture)
from tests.test_push_task import w  # noqa: F401  (fixture)


def readies(gh) -> int:
    return sum(1 for argv, _, _ in gh.calls if argv[1:3] == ["pr", "ready"])


def gate(p, status, name="merge", task="T-1"):  # noqa: F811
    p.sql("INSERT INTO approval (project_id, id, uid, gate, title, task_id, payload, configured_mode, mode, status, created_at)"
          f" SELECT 'p', 'AP-' || (COUNT(*) + 1), 'u' || COUNT(*), '{name}', 'x', '{task}', '{{}}', 'human', 'human', '{status}',"
          " 't' FROM approval")


def at_gate(p):  # noqa: F811
    """The task is in review, with a draft pull request and an open merge gate."""
    p.sql("UPDATE task SET status = 'review'")
    assert p.open()["ok"]
    gate(p, "open")
    p.ready = lambda runner=p.gh: forge_flow.ready_at_gate(p.conn, p.project, "T-1", runner=runner)
    return p


# ---------------------------------------------------------------- when


@pytest.mark.parametrize("status", ["open", "approved"])
def test_the_pull_request_is_marked_ready_once(p, status):  # noqa: F811
    at_gate(p).sql(f"UPDATE approval SET status = '{status}'")
    assert p.ready()["ok"] and p.gh.prs[0]["draft"] is False
    assert (p.row()["forge_state"], p.row()["forge_error"]) == ("pr_ready", None)
    assert p.ready() is None and readies(p.gh) == 1


NOT_NOW = {
    "no gate": lambda p: p.sql("DELETE FROM approval"),
    "the gate was rejected": lambda p: p.sql("UPDATE approval SET status = 'rejected'"),
    "a later gate was rejected": lambda p: (p.sql("UPDATE approval SET status = 'approved'"), gate(p, "rejected")),
    "another gate": lambda p: p.sql("UPDATE approval SET gate = 'question'"),
    "the gate of another task": lambda p: p.sql("UPDATE approval SET task_id = 'T-2'"),
    "back at the builder": lambda p: p.sql("UPDATE task SET status = 'building'"),
    "merged": lambda p: p.sql("UPDATE task SET status = 'done'"),
    "no pull request": lambda p: p.sql("UPDATE task SET pr_number = NULL, forge_state = NULL"),
    "not approved for the forge": lambda p: configure(p.data, "p", p.key, forge={**FORGE, "approved": None}),
    **{k: OFF[k] for k in ("supervised", "push switched off", "gitlab")},
}


@pytest.mark.parametrize("change", NOT_NOW.values(), ids=NOT_NOW)
def test_nothing_is_called(p, change):  # noqa: F811
    change(at_gate(p))
    assert p.ready() is None and readies(p.gh) == 0 and p.gh.prs[0]["draft"] is True


def test_a_stop_is_no_failure(p):  # noqa: F811
    def stopped(argv, **k):
        raise forge_calls.Stopped()
    at_gate(p)
    with pytest.raises(forge_calls.Stopped):
        p.ready(stopped)
    assert (p.row()["forge_state"], p.row()["forge_error"]) == ("pr_open", None) and p.notes() == []


# ---------------------------------------------------------------- a failure


def test_a_failure_is_on_the_page_until_it_works(p):  # noqa: F811
    at_gate(p).gh.fail["ready"] = ("gh: FAKE words (HTTP 502)", 1)
    assert p.ready()["ok"] is False
    [note] = p.notes()
    assert note["id"] == "T-1" and note["text"] == (
        "The pull request is still a draft: GitHub did not do it (HTTP 502). The next push of this task tries again.")
    assert p.conn.execute("SELECT status FROM approval").fetchone()["status"] == "open"
    assert p.ready()["ok"] and p.notes() == []


# ---------------------------------------------------------------- in the app


@pytest.fixture
def app(forge):  # noqa: F811
    """The demo project in autonomous mode; its reviewer approves. Reviews are not posted here."""
    forge.gh, forge.flow = FakeGh(), forge.f.c.app.state.flow
    forge.flow.pr_runner = lambda argv, **k: forge.gh(argv, **k)
    forge.flow.forge_for = lambda project, task: None
    forge.flow.auto_merge_request = True  # as in the app; build_flow turns it off
    configure(forge.data, "demo", forge.key)
    forge.f.ok(forge.f.c.put("/v1/projects/demo/autonomy", json={"autonomy": "autonomous"}))
    forge.gates = lambda: forge.f.sql("SELECT status FROM approval WHERE gate = 'merge'")
    forge.idle = lambda: forge.f.until(lambda: not forge.flow.background, "the steps are over")
    forge.state = lambda tid: forge.f.sql("SELECT forge_state FROM task WHERE id = ?", tid)[0]["forge_state"]
    return forge


@needs_sandbox
def test_the_gate_of_an_approved_review_marks_it_ready_and_an_open_page_hears_it(app, monkeypatch):
    told, publish = [], app.flow.bus.publish
    monkeypatch.setattr(app.flow.bus, "publish", lambda e: (told.append((e["kind"], readies(app.gh))), publish(e)))
    tid = build_one(app.f)[0]
    app.f.until(lambda: app.state(tid) == "pr_ready", "ready")
    app.f.until(lambda: ("task", 1) in told, "the page is told")
    app.idle()
    assert app.gates() and app.gh.prs[0]["draft"] is False and readies(app.gh) == 1


@needs_sandbox
def test_a_pull_request_that_comes_after_the_gate_is_marked_ready_too(app):
    app.gh.fail["create"] = ("gh: Bad gateway (HTTP 502)", 1)
    tid = build_one(app.f)[0]
    app.f.until(app.gates, "the gate")
    app.idle()
    assert app.gh.prs == [] and readies(app.gh) == 0
    app.ended_again(tid)
    app.f.until(lambda: app.state(tid) == "pr_ready", "ready")
    assert len(app.gh.prs) == 1 and readies(app.gh) == 1


@needs_sandbox
def test_the_gate_a_person_asks_for_marks_it_ready(app):
    app.flow.auto_merge_request = False
    tid = build_one(app.f)[0]
    app.f.until(lambda: app.f.sql("SELECT 1 FROM review"), "the review")
    app.idle()
    assert app.gates() == [] and app.state(tid) == "pr_open"
    app.f.ok(app.f.post(f"/tasks/{tid}/merge-request"))
    app.f.until(lambda: app.state(tid) == "pr_ready", "ready")


@needs_sandbox
def test_a_reopened_gate_marks_it_ready(app):
    app.gh.fail["ready"] = ("gh: Bad gateway (HTTP 502)", 1)
    tid = build_one(app.f)[0]
    app.f.until(app.gates, "the gate")
    app.idle()
    assert app.state(tid) == "pr_open"

    def reopen():
        with app.flow.conn() as c:
            c.execute("UPDATE approval SET status = 'rejected' WHERE gate = 'merge'")
            c.commit()
            app.flow._reopen_merge(c, "demo", tid, "the branch moved")
    app.f.c.portal.call(reopen)
    app.f.until(lambda: app.state(tid) == "pr_ready", "ready")


@needs_sandbox
@pytest.mark.parametrize(("hold", "lift"), HOLDS.values(), ids=HOLDS)
def test_a_stop_only_delays_it(app, hold, lift):
    app.gh.fail["ready"] = ("gh: Bad gateway (HTTP 502)", 1)
    tid = build_one(app.f)[0]
    app.f.until(app.gates, "the gate")
    app.idle()
    calls = len(app.gh.calls)
    with app.flow.conn() as c:
        hold(c, "demo", tid)
        c.commit()
    for _ in range(2):
        app.f.c.portal.call(app.flow.ready_held, "demo", tid)
        app.idle()
    assert len(app.gh.calls) == calls and app.state(tid) == "pr_open"
    assert [json.loads(r["args"]) for r in app.f.sql("SELECT args FROM held_step WHERE step = 'ready_held'")] == [["demo", tid]]
    with app.flow.conn() as c:
        lift(c, "demo", tid)
        c.commit()
    for _ in range(2):
        app.f.c.portal.call(app.flow._replay_held)
        app.idle()
    assert app.state(tid) == "pr_ready" and readies(app.gh) == 2  # the failed one and this one
    assert app.f.sql("SELECT 1 FROM held_step") == []
