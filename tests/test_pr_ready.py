"""moshpit takes a task's pull request out of draft when the task is handed over for review. `gh`, the agents and the ssh
in front of the server are fake; the app, the mirror and the server repo are real."""

import asyncio
import json

import pytest

from moshpit import audit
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


def gate(p, status, name="merge", task="T-1", head=None):  # noqa: F811
    """A gate for `head`, else for the commit that was pushed."""
    payload = json.dumps({"head": head or p.sha})
    p.sql("INSERT INTO approval (project_id, id, uid, gate, title, task_id, payload, configured_mode, mode, status, created_at)"
          f" SELECT 'p', 'AP-' || (COUNT(*) + 1), 'u' || COUNT(*), '{name}', 'x', '{task}', '{payload}', 'human', 'human', '{status}',"
          " 't' FROM approval")


def at_gate(p):  # noqa: F811
    """The task is in review, with a draft pull request and an open merge gate."""
    p.sql("UPDATE task SET status = 'review'")
    assert p.open()["ok"]
    gate(p, "open")
    p.ready = lambda runner=p.gh: forge_flow.ready_for_review(p.conn, p.project, "T-1", runner=runner)
    return p


# ---------------------------------------------------------------- when


@pytest.mark.parametrize("status", ["open", "approved"])
def test_the_pull_request_is_marked_ready_once(p, status):  # noqa: F811
    at_gate(p).sql(f"UPDATE approval SET status = '{status}'")
    assert p.ready()["ok"] and p.gh.prs[0]["draft"] is False
    assert (p.row()["forge_state"], p.row()["forge_error"]) == ("pr_ready", None)
    assert p.ready() is None and readies(p.gh) == 1


NOT_NOW = {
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


def test_no_ready_while_the_last_push_failed(p):  # noqa: F811
    at_gate(p)
    audit.record(p.conn, "p", "forge push", "task", "T-1",
                 {"code": "REMOTE_FAILED", "text": "Not pushed: x", "commit": "b" * 40})
    p.conn.commit()
    p.sql("DELETE FROM approval")
    assert p.ready() is None and readies(p.gh) == 0 and p.gh.prs[0]["draft"] is True


def test_no_ready_while_the_last_push_failed_and_the_host_key_is_gone(p):  # noqa: F811
    """The guard reads the task's own last push: an incomplete push setup does not hide a failed one."""
    at_gate(p)
    audit.record(p.conn, "p", "forge push", "task", "T-1",
                 {"code": "REMOTE_FAILED", "text": "Not pushed: x", "commit": "b" * 40})
    p.conn.commit()
    (p.data / "known_hosts" / "p").unlink()  # the push setup is incomplete now: not_pushed lists no task
    p.sql("DELETE FROM approval")
    assert p.ready() is None and readies(p.gh) == 0 and p.gh.prs[0]["draft"] is True


def test_a_failed_push_of_another_task_does_not_hold_it(p):  # noqa: F811
    at_gate(p)
    p.sql("INSERT INTO task (project_id, id, uid, phase_id, title, status, branch, created_by, created_at)"
          " VALUES ('p','T-2','ut2','P-1','t','review','task/T-2','po','t')")
    audit.record(p.conn, "p", "forge push", "task", "T-2",
                 {"code": "REMOTE_FAILED", "text": "Not pushed: x", "commit": "b" * 40})
    p.conn.commit()
    assert p.ready()["ok"] and p.gh.prs[0]["draft"] is False


def test_a_stop_is_no_failure(p):  # noqa: F811
    def stopped(argv, **k):
        raise forge_calls.Stopped()
    at_gate(p)
    with pytest.raises(forge_calls.Stopped):
        p.ready(stopped)
    assert (p.row()["forge_state"], p.row()["forge_error"]) == ("pr_open", None) and p.notes() == []


# ---------------------------------------------------------------- a failure


@pytest.mark.parametrize("state", ["closed", "merged"])
def test_a_pull_request_that_a_person_closed_is_named_and_not_asked_for_again(p, state):  # noqa: F811
    at_gate(p).gh.prs[0]["state"] = state
    assert p.ready()["ok"] is False
    rows = p.conn.execute("SELECT COUNT(*) FROM audit_event").fetchone()[0]
    assert p.ready() is None and readies(p.gh) == 1
    assert p.conn.execute("SELECT COUNT(*) FROM audit_event").fetchone()[0] == rows
    assert [n["text"] for n in p.notes()] == [
        "The pull request is closed on GitHub. moshpit does not open another one or change this one. If you open it again, mark it ready there."]


WHY = {
    "a server error": ("gh: FAKE words (HTTP 502)", "GitHub did not do it (HTTP 502)"),
    "an error of moshpit": (ValueError("FAKE words"), "moshpit could not mark it ready; the audit log says why"),
}


@pytest.mark.parametrize(("error", "says"), WHY.values(), ids=WHY)
def test_the_page_says_why_a_ready_step_failed(p, error, says):  # noqa: F811
    def broken(argv, **k):
        raise error
    at_gate(p)
    if isinstance(error, str):
        p.gh.fail["ready"] = (error, 1)
    p.ready(p.gh if isinstance(error, str) else broken)
    assert [n["text"] for n in p.notes()] == [
        f"The pull request is still a draft: {says}. The next push or merge gate of this task tries again."]


def test_a_failure_is_on_the_page_until_it_works(p):  # noqa: F811
    at_gate(p).gh.fail["ready"] = ("gh: FAKE words (HTTP 502)", 1)
    assert p.ready()["ok"] is False
    [note] = p.notes()
    assert note["id"] == "T-1" and note["text"] == (
        "The pull request is still a draft: GitHub did not do it (HTTP 502). The next push or merge gate of this task tries again.")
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
    forge.why = lambda tid: why_not_ready(forge, tid)
    forge.ready = lambda tid: ready(forge, tid)
    return forge


def why_not_ready(app, tid):
    """The task, its gates, its audit rows and the steps still running. A step that has nothing to do returns without a
    log line, so a wait that ends in nothing says this."""
    task = app.f.sql("SELECT status, forge_state, forge_error, merges_on_github, pr_number FROM task WHERE id = ?", tid)
    gates = app.f.sql("SELECT gate, status FROM approval WHERE task_id = ?", tid)
    rows = app.f.sql("SELECT action, detail FROM audit_event ORDER BY id DESC LIMIT 40")
    running = sorted(f"{t.get_name()} {t.get_coro().__name__}" for t in list(app.flow.background))
    return "\n".join([f"task: {[dict(r) for r in task]}", f"gates: {[dict(r) for r in gates]}", f"running: {running}",
                      *(f"audit: {r['action']} {(r['detail'] or '')[:300]}" for r in reversed(rows))])


def ready(app, tid):
    """Wait for the task's pull request to leave draft."""
    try:
        app.f.until(lambda: app.state(tid) == "pr_ready", "ready")
    except AssertionError as e:
        raise AssertionError(f"{e}\n{app.why(tid)}") from None


@needs_sandbox
def test_a_pull_request_that_did_not_come_is_explained(app):
    app.gh.fail["create"] = ("gh: Bad gateway (HTTP 502)", 1)
    tid = build_one(app.f)[0]
    app.f.until(app.gates, "the gate")
    app.idle()
    why = app.why(tid)
    assert "'forge_error': 'pr_failed'" in why and "audit: forge pr " in why and "Bad gateway" in why


@needs_sandbox
def test_the_gate_of_an_approved_review_marks_it_ready_and_an_open_page_hears_it(app, monkeypatch):
    told, publish = [], app.flow.bus.publish
    monkeypatch.setattr(app.flow.bus, "publish", lambda e: (told.append((e["kind"], readies(app.gh))), publish(e)))
    tid = build_one(app.f)[0]
    app.ready(tid)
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
    app.ready(tid)
    assert len(app.gh.prs) == 1 and readies(app.gh) == 1


@needs_sandbox
def test_the_ready_step_waits_for_a_push_of_the_project(app):
    app.gh.fail["ready"] = ("gh: Bad gateway (HTTP 502)", 1)
    tid = build_one(app.f)[0]
    app.f.until(app.gates, "the gate")
    app.idle()
    lock, calls = app.flow._push_locks["demo"], len(app.gh.calls)
    app.f.c.portal.call(lock.acquire)  # a push runs
    app.f.c.portal.call(app.flow.ready_held, "demo", tid)
    app.f.c.portal.call(asyncio.sleep, 0.5)
    assert len(app.gh.calls) == calls and app.flow.background
    app.f.c.portal.call(lock.release)
    app.ready(tid)


@needs_sandbox
def test_the_pull_request_is_ready_before_a_person_asks_for_the_merge(app):
    """The pull request leaves draft at review start; asking for the merge raises the gate, it does not ready the pull request."""
    app.flow.auto_merge_request = False
    tid = build_one(app.f)[0]
    app.f.until(lambda: app.f.sql("SELECT 1 FROM review"), "the review")
    app.idle()
    assert app.gates() == [] and app.state(tid) == "pr_ready"  # ready at review start: no gate and no ask yet
    app.f.ok(app.f.post(f"/tasks/{tid}/merge-request"))  # a person asks for the merge
    app.f.until(app.gates, "the merge gate")
    app.idle()
    assert app.state(tid) == "pr_ready" and readies(app.gh) == 1  # the ask raised the gate; ready was the one call


@needs_sandbox
def test_a_failed_ready_step_is_tried_again_when_the_merge_gate_opens(app):
    """The ready step fails at review start; when the merge gate opens it is tried again, and the pull request leaves draft."""
    app.gh.fail["ready"] = ("gh: Bad gateway (HTTP 502)", 1)  # the first ready attempt fails
    tid = build_one(app.f)[0]
    app.f.until(app.gates, "the gate")
    app.idle()
    assert app.state(tid) == "pr_ready" and readies(app.gh) == 2  # the failed one at review start and this one at the gate


@needs_sandbox
@pytest.mark.parametrize(("hold", "lift"), HOLDS.values(), ids=HOLDS)
def test_a_stop_only_delays_it(app, hold, lift):
    """A stop delays the ready step: it is refused and kept held, and it runs when the hold is lifted."""
    app.flow.auto_merge_request = False  # no merge gate: the ready step runs at review start only
    app.gh.fail["ready"] = ("gh: Bad gateway (HTTP 502)", 1)  # the ready step at review start fails
    tid = build_one(app.f)[0]
    app.f.until(lambda: app.f.sql("SELECT 1 FROM review"), "the review")
    app.idle()
    assert app.state(tid) == "pr_open"  # the failed ready left the pull request a draft, and the review went on
    calls = len(app.gh.calls)
    with app.flow.conn() as c:
        hold(c, "demo", tid)
        c.commit()
    for _ in range(2):
        app.f.c.portal.call(app.flow.ready_held, "demo", tid)
        app.idle()
    assert len(app.gh.calls) == calls and app.state(tid) == "pr_open"  # the stop refused the ready step: no call was made
    assert [json.loads(r["args"]) for r in app.f.sql("SELECT args FROM held_step WHERE step = 'ready_held'")] == [["demo", tid]]
    with app.flow.conn() as c:
        lift(c, "demo", tid)
        c.commit()
    for _ in range(2):
        app.f.c.portal.call(app.flow._replay_held)
        app.idle()
    assert app.state(tid) == "pr_ready" and readies(app.gh) == 2  # the failed one and this one
    assert app.f.sql("SELECT 1 FROM held_step") == []


@needs_sandbox
def test_a_wait_that_ends_in_nothing_says_why(app, monkeypatch):
    app.gh.fail["create"] = ("gh: Bad gateway (HTTP 502)", 1)
    tid = build_one(app.f)[0]
    app.f.until(app.gates, "the gate")
    app.idle()
    monkeypatch.setattr("tests.waiting.WAIT_S", 0.2)
    with pytest.raises(AssertionError) as e:
        app.ready(tid)
    text = str(e.value)
    assert text.startswith("timed out after 0s: ready") and "'forge_error': 'pr_failed'" in text and "Bad gateway" in text
