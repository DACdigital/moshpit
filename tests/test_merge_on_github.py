"""moshpit merges the pull request on GitHub (switched off). Here: the pull request goes back to draft when rework starts,
and a reopened one is used again. `gh`, the agents and the ssh in front of the server are fake."""

import pytest

from moshpit import stops
from moshpit.flow import forge_flow
from tests.flow_env import noop
from tests.test_flow import build_flow, build_one  # noqa: F401  (build_flow is a fixture)
from tests.test_open_pr import FORGE, OFF, configure, p  # noqa: F401  (p is a fixture)
from tests.test_pr_ready import app, at_gate, gate, readies  # noqa: F401  (app is a fixture)
from tests.test_push_caller import forge, needs_sandbox  # noqa: F401  (forge is a fixture)
from tests.test_push_task import w  # noqa: F401  (fixture)


def undone(gh) -> int:
    return sum(1 for argv, _, _ in gh.calls if argv[1:3] == ["pr", "ready"] and "--undo" in argv)


def reworked(p):  # noqa: F811
    """A ready pull request whose task is back at its builder."""
    at_gate(p)
    assert p.ready()["ok"]
    p.sql("UPDATE approval SET status = 'rejected'")
    p.sql("UPDATE task SET status = 'building'")
    p.draft = lambda: forge_flow.draft_again(p.conn, p.project, "T-1", runner=p.gh)
    return p


def test_rework_takes_the_pull_request_back_to_draft_and_the_next_gate_readies_it_again(p):  # noqa: F811
    reworked(p)
    assert p.draft()["ok"] and p.gh.prs[0]["draft"] is True and p.row()["forge_state"] == "pr_open"
    assert p.draft() is None and undone(p.gh) == 1
    p.sql("UPDATE task SET status = 'review'")
    gate(p, "open")
    assert p.ready()["ok"] and p.gh.prs[0]["draft"] is False


def test_a_failed_call_still_readies_the_pull_request_at_the_next_gate(p):  # noqa: F811
    reworked(p).gh.fail["ready"] = ("gh: FAKE words (HTTP 502)", 1)
    assert p.draft()["ok"] is False and p.row()["forge_state"] == "pr_open"
    p.sql("UPDATE task SET status = 'review'")
    gate(p, "open")
    assert p.ready()["ok"] and p.gh.prs[0]["draft"] is False


NOT_REWORK = {
    "still at the gate": lambda p: p.sql("UPDATE task SET status = 'review'"),
    "never readied": lambda p: p.sql("UPDATE task SET forge_state = 'pr_open'"),
    "no pull request": lambda p: p.sql("UPDATE task SET pr_number = NULL"),
    "not approved for the forge": lambda p: configure(p.data, "p", p.key, forge={**FORGE, "approved": None}),
    **{k: OFF[k] for k in ("supervised", "push switched off", "gitlab")},
}


@pytest.mark.parametrize("change", NOT_REWORK.values(), ids=NOT_REWORK)
def test_nothing_is_taken_back(p, change):  # noqa: F811
    change(reworked(p))
    assert p.draft() is None and undone(p.gh) == 0 and p.gh.prs[0]["draft"] is False


def test_a_pull_request_that_a_person_reopened_is_readied_again(p):  # noqa: F811
    at_gate(p).gh.prs[0]["state"] = "closed"
    assert p.ready()["ok"] is False
    p.gh.prs[0]["state"] = "open"
    assert p.ready() is None  # switched off: as before, moshpit does not ask again
    out = forge_flow.ready_at_gate(p.conn, p.project, "T-1", runner=p.gh, reopened=True)
    assert out["ok"] and p.gh.prs[0]["draft"] is False and p.row()["forge_error"] is None


@needs_sandbox
@pytest.mark.parametrize("on", [True, False], ids=["switched on", "switched off"])
def test_a_builder_that_starts_again_takes_it_back_to_draft(app, on):  # noqa: F811
    app.flow.merge_on_github = on
    tid = build_one(app.f)[0]
    app.f.until(lambda: app.state(tid) == "pr_ready", "ready")
    app.idle()
    gate_id = app.f.sql("SELECT id FROM approval WHERE gate = 'merge'")[0]["id"]
    app.f.script.on["backend-dev"] = noop  # the rework does not report done: the task stays with its builder
    app.f.ok(app.f.decide(gate_id, "reject", note="change it"))
    app.f.until(lambda: app.f.sql("SELECT 1 FROM task WHERE id = ? AND status = 'building'", tid), "rework")
    if on:
        app.f.until(lambda: app.state(tid) == "pr_open", "draft again")
        app.f.until(lambda: app.gh.prs[0]["draft"] is True, "GitHub has it")
    app.idle()
    assert undone(app.gh) == on and app.gh.prs[0]["draft"] is on


@needs_sandbox
def test_a_stop_during_the_way_back_to_draft_is_quiet(app, caplog):  # noqa: F811
    app.flow.merge_on_github = True
    tid = build_one(app.f)[0]
    app.f.until(lambda: app.state(tid) == "pr_ready", "ready")
    app.idle()
    with app.flow.conn() as c:
        c.execute("UPDATE task SET status = 'building'")
        stops.stop_work(c, "demo", tid)
        c.commit()
    app.f.c.portal.call(app.flow.draft_again, "demo", tid)
    assert undone(app.gh) == 0 and app.state(tid) == "pr_open"


@needs_sandbox
def test_rework_that_starts_while_the_ready_call_runs_is_taken_back_after_it(app):  # noqa: F811
    app.flow.merge_on_github = True
    tid = build_one(app.f)[0]
    app.f.until(lambda: app.state(tid) == "pr_ready", "ready")
    app.idle()

    def write(sql):
        with app.flow.conn() as c:
            c.execute(sql)
            c.commit()

    def start():
        with app.flow.conn() as c:
            app.flow.builder_starts(c, app.flow.project(c, "demo"), tid)
            c.commit()
    write("UPDATE task SET status = 'building', forge_state = 'pr_open'")  # the call has not stored its end yet
    lock = app.flow._push_locks["demo"]
    app.f.c.portal.call(lock.acquire)  # the ready call holds it
    app.f.c.portal.call(start)
    write("UPDATE task SET forge_state = 'pr_ready'")
    app.f.c.portal.call(lock.release)
    app.idle()
    assert undone(app.gh) == 1 and app.state(tid) == "pr_open"
