"""moshpit merges the pull request on GitHub (switched off). Here: the pull request leaves draft when the task is handed
over for review, stays ready while findings are fixed, and a reopened one is used again. `gh`, the agents and the ssh in
front of the server are fake."""

import pytest

from moshpit.flow import forge_flow, github_wait
from tests.flow_env import noop
from tests.test_flow import build_flow, build_one  # noqa: F401  (build_flow is a fixture)
from tests.test_open_pr import FORGE, OFF, configure, p  # noqa: F401  (p is a fixture)
from tests.test_pr_ready import app, at_gate, readies  # noqa: F401  (app is a fixture)
from tests.test_push_caller import forge, needs_sandbox  # noqa: F401  (forge is a fixture)
from tests.test_push_task import w  # noqa: F401  (fixture)


def undone(gh) -> int:
    return sum(1 for argv, _, _ in gh.calls if argv[1:3] == ["pr", "ready"] and "--undo" in argv)


def test_a_pull_request_that_a_person_reopened_is_readied_again(p):  # noqa: F811
    at_gate(p).gh.prs[0]["state"] = "closed"
    assert p.ready()["ok"] is False
    p.gh.prs[0]["state"] = "open"
    assert p.ready() is None  # switched off: as before, moshpit does not ask again
    out = forge_flow.ready_for_review(p.conn, p.project, "T-1", runner=p.gh, reopened=True)
    assert out["ok"] and p.gh.prs[0]["draft"] is False and p.row()["forge_error"] is None


# -------------------------------------------- the pull request leaves draft when the task is handed over for review


@needs_sandbox
def test_the_pull_request_is_ready_when_the_task_is_handed_over_for_review(app):  # noqa: F811
    """No merge gate is needed: the task is in review and the pull request exists, so it leaves draft."""
    app.flow.auto_merge_request = False  # no merge gate is raised for this task at all
    tid = build_one(app.f)[0]
    app.f.until(lambda: app.f.sql("SELECT 1 FROM review"), "the review")
    app.idle()
    assert app.gates() == []  # no merge gate was raised
    assert app.state(tid) == "pr_ready"  # it left draft when the task was handed over for review


@needs_sandbox
def test_rework_leaves_the_pull_request_ready(app):  # noqa: F811
    """A send-back does not take the ready pull request back to draft: it stays ready while findings are fixed."""
    app.flow.merge_on_github = True
    tid = build_one(app.f)[0]
    app.f.until(lambda: app.state(tid) == "pr_ready", "ready")
    app.idle()
    gate_id = app.f.sql("SELECT id FROM approval WHERE gate = 'merge'")[0]["id"]
    app.f.script.on["backend-dev"] = noop  # the rework does not report done: the task stays with its builder
    app.f.ok(app.f.decide(gate_id, "reject", note="change it"))
    app.f.until(lambda: app.f.sql("SELECT 1 FROM task WHERE id = ? AND status = 'building'", tid), "rework")
    app.idle()
    assert undone(app.gh) == 0  # nothing was sent back to draft
    assert app.state(tid) == "pr_ready" and app.gh.prs[0]["draft"] is False  # it stays ready


@needs_sandbox
def test_a_ready_pull_request_without_an_approval_is_not_due_for_a_merge(app):  # noqa: F811
    """Ready is not approved: with no approved merge gate the merge timer does not pick the task up; it is not due for a merge."""
    app.flow.merge_on_github = True
    app.flow.auto_merge_request = False  # no merge gate is raised: nothing approves the task
    tid = build_one(app.f)[0]
    app.f.until(lambda: app.f.sql("SELECT 1 FROM review"), "the review")
    app.idle()
    assert app.state(tid) == "pr_ready"  # ready at review start
    assert app.gates() == []  # but no merge gate was raised
    with app.flow.conn() as c:
        due = [row["id"] for row in github_wait.due(c, "demo")]
    assert tid not in due  # the merge timer does not pick it up: no approved merge gate
    assert app.f.task(tid)["status"] == "review"  # the task is still in review, not merged


@needs_sandbox
def test_a_failed_ready_step_does_not_block_the_review(app):  # noqa: F811
    """The ready step is tried at review start; when GitHub refuses it the review still goes on and the task stays in review."""
    app.flow.auto_merge_request = False  # the ready step runs at review start, with no merge gate
    app.gh.fail["ready"] = ("gh: Bad gateway (HTTP 502)", 50)  # every ready attempt fails
    tid = build_one(app.f)[0]
    app.f.until(lambda: app.f.sql("SELECT 1 FROM review"), "the review")  # the review is posted despite the failed ready
    app.idle()
    assert app.f.task(tid)["status"] == "review"  # the task is in review: the failed ready did not block it
    assert readies(app.gh) >= 1  # the ready step was tried and failed; on the base it is never tried here


# ---------------------------------------------------------------- how a task merges


GETS_A_PR = {
    "set up": (lambda p: None, True),
    "not approved": (lambda p: configure(p.data, "p", p.key, forge={**FORGE, "approved": None}), True),
    "no token file": (lambda p: configure(p.data, "p", p.key, forge={**FORGE, "token": "other"}), True),
    "no forge section": (lambda p: configure(p.data, "p", p.key, forge=None), False),
    **{k: (OFF[k], False) for k in ("supervised", "push switched off", "gitlab")},
    "no remote": (lambda p: configure(p.data, "p", p.key, remote=""), False),
    "a misspelled key in push": (lambda p: configure(p.data, "p", p.key, task_branchs=True), None),
    "task_branches is not a yes or no": (lambda p: configure(p.data, "p", p.key, task_branches="yes"), None),
    "branches that keep task branches in": (lambda p: configure(p.data, "p", p.key, branches=["main"]), None),
    "push is not a mapping": (lambda p: (p.data / "integrations.yaml").write_text("p: {forge: {}, push: origin}\n"), None),
    "a file nobody can read": (lambda p: (p.data / "integrations.yaml").write_text("p: [\n"), None),
}


@pytest.mark.parametrize(("change", "gets"), GETS_A_PR.values(), ids=GETS_A_PR)
def test_which_projects_merge_on_github(p, change, gets):  # noqa: F811
    change(p)
    assert forge_flow.gets_pr(p.conn, p.project) is gets


def approved_at_the_gate(app, on):  # noqa: F811
    """A task built with the switch `on`, at its open merge gate. Returns (task id, gate id)."""
    app.flow.merge_on_github = on
    tid = build_one(app.f)[0]
    app.f.until(lambda: app.state(tid) == "pr_ready", "ready")
    app.idle()
    return tid, app.f.sql("SELECT id FROM approval WHERE gate = 'merge'")[0]["id"]


def recorded(app, tid):  # noqa: F811
    return app.f.sql("SELECT merges_on_github FROM task WHERE id = ?", tid)[0]["merges_on_github"]


SUPERVISED = "UPDATE project SET autonomy = 'supervised'"  # now the settings ask for no pull request
ONE_SIGN = {
    "recorded at build start": (SUPERVISED, "UPDATE task SET pr_number = NULL"),
    "it has a pull request": (SUPERVISED, "UPDATE task SET merges_on_github = 0"),
    "the settings ask for one now": ("UPDATE task SET pr_number = NULL, merges_on_github = 0",),
}


@needs_sandbox
@pytest.mark.parametrize("leave", ONE_SIGN.values(), ids=ONE_SIGN)
def test_such_a_task_is_not_merged_here(app, leave):  # noqa: F811
    tid, gate_id = approved_at_the_gate(app, on=True)
    assert recorded(app, tid) == 1
    with app.flow.conn() as c:
        for change in leave:
            c.execute(change)
        c.commit()
    not_merged(app, tid, gate_id, "MERGES_ON_GITHUB")


@needs_sandbox
def test_settings_nobody_can_read_merge_nothing_here(app):  # noqa: F811
    tid, gate_id = approved_at_the_gate(app, on=True)
    with app.flow.conn() as c:
        c.execute("UPDATE task SET pr_number = NULL, merges_on_github = 0")
        c.commit()
    configure(app.data, "demo", app.key, task_branchs=True)
    not_merged(app, tid, gate_id, "MERGES_ON_GITHUB")


def not_merged(app, tid, gate_id, code):  # noqa: F811
    main = app.f.git("rev-parse", "main")
    app.f.decide(gate_id)
    app.idle()
    assert app.f.task(tid)["status"] == "review" and app.f.git("rev-parse", "main") == main
    [row] = app.f.sql("SELECT json_extract(detail, '$.code') AS code FROM audit_event WHERE object_id = ?"
                      " AND json_extract(detail, '$.step') = 'merge'", gate_id)
    assert row["code"] == code


@needs_sandbox
def test_switched_off_a_task_with_a_pull_request_merges_here_as_before(app):  # noqa: F811
    tid, gate_id = approved_at_the_gate(app, on=False)
    assert recorded(app, tid) == 0
    app.f.ok(app.f.decide(gate_id))
    app.f.until(lambda: app.f.task(tid)["status"] == "done", "merged")


@needs_sandbox
def test_only_a_build_start_records_how_a_task_merges(app):  # noqa: F811
    tid, _ = approved_at_the_gate(app, on=True)
    with app.flow.conn() as c:
        c.execute("UPDATE task SET merges_on_github = 0")
        app.flow.builder_starts(c, app.flow.project(c, "demo"), tid)  # the task is in review: a reviewer's start
        c.commit()
    assert recorded(app, tid) == 0


@pytest.mark.parametrize("on", [True, False], ids=["switched on", "switched off"])
def test_the_sign_is_recorded_before_the_call_that_opens_a_pull_request(p, on):  # noqa: F811
    p.sql("UPDATE task SET merges_on_github = 0")
    seen = []

    def gh(argv, **kw):
        if "POST" in argv:  # the create
            seen.append(p.row()["merges_on_github"])
        return p.gh(argv, **kw)

    forge_flow.open_after_push(p.conn, p.project, "T-1", run_id="R-1", sha=p.sha, runner=gh, merges_on_github=on)
    assert seen == [int(on)]
