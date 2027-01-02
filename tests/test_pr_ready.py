"""moshpit takes a task's pull request out of draft when the task's merge gate opens. `gh`, the agents and the ssh in
front of the server are fake; the app, the mirror and the server repo are real."""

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


def push_failed(p):  # noqa: F811
    audit.record(p.conn, "p", "forge push", "task", "T-1", {"code": "REMOTE_FAILED", "text": "Not pushed: x", "commit": p.sha})
    p.conn.commit()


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
    "the commit at the gate is not on GitHub": lambda p: (p.sql("DELETE FROM approval"), gate(p, "open", head="b" * 40)),
    "a gate that names no commit": lambda p: p.sql("UPDATE approval SET payload = '{}'"),
    "the last push failed": lambda p: push_failed(p),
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


def test_after_a_push_that_failed_the_next_one_that_works_marks_it_ready(p):  # noqa: F811
    at_gate(p)
    old, p.sha = p.sha, p.imported(p.commit({"round2.txt": "x\n"}))
    p.sql("DELETE FROM approval")
    gate(p, "open")
    assert p.ready() is None
    [note] = p.notes()
    assert note["text"] == ("The pull request is still a draft: the commit at the merge gate is not on GitHub yet. "
                            "The next push or merge gate of this task tries again.")
    assert p.push()["code"] == "OK" and p.sha != old
    assert p.ready()["ok"] and readies(p.gh) == 1 and p.notes() == []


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
def test_the_gate_a_person_asks_for_marks_it_ready(app):
    app.flow.auto_merge_request = False
    tid = build_one(app.f)[0]
    app.f.until(lambda: app.f.sql("SELECT 1 FROM review"), "the review")
    app.idle()
    assert app.gates() == [] and app.state(tid) == "pr_open"
    app.f.ok(app.f.post(f"/tasks/{tid}/merge-request"))
    app.ready(tid)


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
    app.ready(tid)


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
