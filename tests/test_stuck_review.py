"""A failed review step shows up: a stuck task, a card with the cause and the fix, a message to the lead.
Your move never says "All quiet" while a task is stalled or stuck, and a card button never leads to the screen
the card is shown on."""

import inspect
import json
import re
import threading
from pathlib import Path

import pytest

from moshpit import audit, commands
from moshpit.events import EventBus
from moshpit.flow import next_action, start_queue
from moshpit.gates import approvals, questions
from moshpit.gates.errors import GateError
from moshpit.runs.manager import RunError
from moshpit.sync import sync_project
from moshpit.template import write_template
from tests.command_store import clear, set_command
from tests.flow_env import BAD_ADD, GOOD_ADD, PLAN, builder, commit_in
from tests import task_helpers as tasks

OLD = "2020-01-01T00:00:00+00:00"
MISSING = "moshpit does not know your test command yet. Accept or type it under Commands to review"


@pytest.fixture
def build_flow(build_api):
    client, f = build_api()
    with client:
        yield f


def _clear_test_command(f):
    with f.c.app.state.flow.conn() as c:
        clear(c, "test")


def test_a_review_step_that_fails_marks_the_task_and_tells_the_card_and_the_lead(build_flow):
    f = build_flow
    _clear_test_command(f)
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
    tid = f.plan_and_approve_specs(PLAN)[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.wait_task(tid, "stuck")
    card = f.until(lambda: (a := f.get("/next").json()["action"])["kind"] == "stuck" and a, "stuck card")
    assert tid in card["title"] and "Implement add()" in card["title"]
    assert MISSING in card["detail"]
    f.until(lambda: [t for role, t in f.script.calls if role == "lead" and MISSING in t
                     and tid in t], "message to the lead that names the task")
    stalled = f.get("/next").json()["stalled"]
    assert [(s["id"], s["hint"]) for s in stalled] == [(tid, card["detail"])]  # the panel and the card agree


def test_any_error_in_the_review_step_marks_the_task_stuck(build_flow, monkeypatch):
    f = build_flow

    def boom(*a, **k):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr("moshpit.flow.checks.run_checks", boom)
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
    tid = f.plan_and_approve_specs(PLAN)[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.wait_task(tid, "stuck")
    card = f.get("/next").json()["action"]
    assert card["kind"] == "stuck" and "RuntimeError" in card["detail"] and "disk on fire" not in card["detail"]  # the type, never the text


@pytest.fixture
def pid(conn, repo):
    write_template(repo, "Demo", "demo")
    sync_project(conn, repo)
    conn.execute("UPDATE project SET current_phase = 'build' WHERE id = 'demo'")
    set_command(conn, "test", "true")
    conn.commit()
    return "demo"


def _task(conn, status, created_at=None):
    tid = tasks.create_task(conn, "demo", "Fix the thing", actor_id="t")
    conn.execute("UPDATE task SET status = ?, created_at = COALESCE(?, created_at) WHERE id = ?", (status, created_at, tid))
    conn.commit()
    return tid


@pytest.mark.parametrize("status,created", [("stuck", None), ("review", OLD), ("building", OLD)])
def test_the_card_is_never_all_quiet_while_a_task_is_stalled_or_stuck(conn, pid, status, created):
    tid = _task(conn, status, created)
    out = next_action.compute(conn, pid)
    assert [s["id"] for s in out["stalled"]] == [tid]
    act = out["action"]
    assert act["kind"] != "idle" and "All quiet" not in act["title"]
    assert tid in act["title"] and "Fix the thing" in act["title"]


def _agent(conn, role):
    return conn.execute("SELECT id FROM agent WHERE project_id = 'demo' AND role_id = ? LIMIT 1", (role,)).fetchone()["id"]


def _phase(conn, phase):
    conn.execute("UPDATE project SET current_phase = ? WHERE id = 'demo'", (phase,))


def _risky(conn):
    approvals.raise_gate(conn, EventBus(), "demo", "risky", "Allow Bash(rm x)", agent_id=_agent(conn, "backend-dev"),
                         payload={"command": "rm x"})


def _question(conn):
    items = questions.check_batch([{"question": "q?", "why": "w", "suggested_answer": "s"}])
    questions.raise_batch(conn, EventBus(), "demo", items, role="analyst", agent_id=_agent(conn, "analyst"),
                          run_id=None, task_id=None)


def _sign(conn):
    _phase(conn, "discovery")
    approvals.raise_gate(conn, EventBus(), "demo", "phase", "Sign discovery", payload={"phase_id": "discovery"})


def _approve(conn):
    approvals.raise_gate(conn, EventBus(), "demo", "dependency", "Add left-pad", payload={"package": "left-pad"})


def _draft_spec(conn):
    """A task waits for a spec that is a draft, and no approval is open for it."""
    tid = _task(conn, "spec")
    conn.execute("UPDATE task SET item_id = 'R-1' WHERE id = ?", (tid,))
    conn.execute("INSERT INTO spec (project_id, item_id, body, status) VALUES ('demo', 'R-1', 'body', 'draft')")


def _waiting_setup(conn):
    _task(conn, "ready")
    commands.propose(conn, "demo", "setup", "make setup", None, None, "from the repository")


def _lead_gate(conn):
    """A spec approval that the lead decides, with no run of the lead."""
    _task(conn, "done")
    conn.execute("INSERT INTO approval (project_id, id, uid, gate, title, status, configured_mode, mode, payload,"
                 " created_at) VALUES ('demo', 'AP-L1', 'ul1', 'spec', 'Approve spec', 'open', 'lead', 'lead', '{}',"
                 " '2026-01-01T00:00:00Z')")


def _no_reviewer(c):
    _task(c, "review")
    c.execute("UPDATE agent SET def_status = 'retired' WHERE role_id = 'reviewer'")
    start_queue.enqueue(c, "demo", c.execute("SELECT id FROM task").fetchone()["id"], "review", "reviewer", {})


def _where_next(conn):
    """A signed reading with nothing planned: the "Where next?" page is the move."""
    repo = conn.execute("SELECT repo_path FROM project WHERE id = 'demo'").fetchone()[0]
    conn.execute("INSERT INTO attach (id, name, repo_path, state, branch, commit_sha, created_at)"
                 " VALUES ('wn-signed', 'Signed reading', ?, 'signed', 'main', ?, '2026-12-30T00:00:00+00:00')",
                 (repo, "a" * 40))
    conn.commit()


# kind -> how to reach it. "pin" kinds already had a button to another screen before the rule: the case pins it.
CARD_CASES = {
    "start": (lambda c: _phase(c, "discovery"), "pin"),
    "start_design": (lambda c: _phase(c, "design"), "pin"),
    "unblock": (_risky, "pin"),
    "answer": (_question, "pin"),
    "sign": (_sign, "pin"),
    "approve": (_approve, "pin"),
    "plan": (lambda c: None, "new"),
    "draft_spec": (_draft_spec, "new"),
    "dispatch": (lambda c: _task(c, "ready"), "new"),
    "idle": (lambda c: _task(c, "done"), "new"),
    "stuck": (lambda c: _task(c, "stuck"), "new"),
    "accept_command": (_waiting_setup, "new"),
    "no_agent": (_no_reviewer, "new"),
    "setup": (lambda c: clear(c, "test"), "new"),
    "lead_waits": (lambda c: _lead_gate(c), "new"),
    "where_next": (_where_next, "new"),
}
# Kinds that need a running crew, a finished document or a design with screens: reaching them here would fake the
# whole flow. They go through the same act() as the rest, which is the one place the rule is kept.
NOT_REACHED = {"send_back", "review_design", "human_done", "wait"}


def test_the_table_lists_every_card_kind_next_action_can_return():
    kinds = set(re.findall(r'act\(\s*"(\w+)"', inspect.getsource(next_action)))
    assert kinds == set(CARD_CASES) | NOT_REACHED


# cards of the home screen whose button does the thing itself: kind -> what it does
DOES = {"plan": "plan", "dispatch": "dispatch", "idle": "plan_more", "setup": "plan", "draft_spec": "spec_gate"}


def assert_the_card_can_be_acted_on(act):
    """Every "your move" card has a way to do it: a button that does it (`do`), a screen to open, or the words that
    make the page show the "Show the command" button."""
    if act.get("do"):
        assert act["primary"]
    elif act["screen"] is None:
        assert act["primary"] is None and "Commands to review" in act["detail"]
    else:
        assert act["screen"] != "home" and act["primary"]


@pytest.mark.parametrize("kind", sorted(CARD_CASES))
def test_every_card_that_is_your_move_can_be_acted_on(conn, pid, kind):
    setup, _ = CARD_CASES[kind]
    setup(conn)
    conn.commit()
    card = next_action.compute(conn, pid)
    act = card["action"]
    assert act["kind"] == kind and card["waiting_on"] == "you"
    assert_the_card_can_be_acted_on(act)
    assert act.get("do") == DOES.get(kind)


def test_a_setup_card_with_a_command_to_accept_leads_to_it(conn, pid):
    clear(conn, "test")
    commands.propose(conn, "demo", "test", "make test", None, None, "from the repository")
    conn.commit()
    act = next_action.compute(conn, pid)["action"]
    assert act["kind"] == "setup" and "do" not in act
    assert_the_card_can_be_acted_on(act)


def _agent_at_work(conn, role):
    conn.execute("UPDATE agent SET status = 'running' WHERE project_id = 'demo' AND role_id = ?", (role,))
    conn.commit()


def test_the_lead_card_does_not_cover_others_at_work(conn, pid):
    _lead_gate(conn)
    _agent_at_work(conn, "lead")
    _agent_at_work(conn, "backend-dev")
    act = next_action.compute(conn, pid)["action"]
    assert act["kind"] == "wait" and "are on it" in act["title"], act


def test_no_second_button_while_agents_work(conn, pid):
    clear(conn, "test")
    _agent_at_work(conn, "backend-dev")
    act = next_action.compute(conn, pid)["action"]
    assert act["kind"] == "setup" and "also" not in act, act


def test_a_lead_that_is_running_is_said_to_be_deciding(conn, pid):
    _lead_gate(conn)
    conn.execute("UPDATE agent SET status = 'running' WHERE project_id = 'demo' AND role_id = 'lead'")
    conn.commit()
    card = next_action.compute(conn, pid)
    assert (card["action"]["title"], card["waiting_on"]) == ("The lead is deciding", "agents")


@pytest.mark.parametrize("command", ["none", "waits for acceptance", "planned", "autonomous", "busy"])
def test_the_setup_card_button_follows_what_is_missing(conn, pid, monkeypatch, command):
    clear(conn, "test")
    if command == "waits for acceptance":
        commands.propose(conn, "demo", "test", "make test", None, None, "from the repository")
    if command == "planned":
        _task(conn, "done")
    if command == "busy":
        conn.execute("UPDATE agent SET status = 'running' WHERE project_id = 'demo' AND role_id <> 'lead'")
        # moshpit is working: the planner start waits for the quiet
    if command == "autonomous":
        monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", True)
        conn.execute("UPDATE project SET autonomy = 'autonomous' WHERE id = 'demo'")
    conn.commit()
    act = next_action.compute(conn, pid)["action"]
    assert act["kind"] == "setup"
    assert_the_card_can_be_acted_on(act)
    if command == "none":  # nothing to accept yet, and the planner needs no test command: its start is the way on
        assert (act["primary"], act["do"]) == ("Start planning", "plan")
    elif command == "waits for acceptance":  # the words name the command; the page shows it under Commands to review
        assert act["primary"] is None and "do" not in act
    else:  # planned, autonomous or busy: the button that was already there
        assert (act["primary"], act["do"]) == ("Sync the project", "sync")


def test_planning_that_moshpit_gave_up_on_can_be_started_by_a_person(conn, pid, monkeypatch):
    monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", True)
    conn.execute("UPDATE project SET autonomy = 'autonomous' WHERE id = 'demo'")
    audit.record(conn, "demo", "autopilot gave up", "autopilot", "planning", {"reason": "the planner failed"},
                 actor_type="moshpit", actor_id="moshpit")
    conn.commit()
    act = next_action.compute(conn, pid)["action"]
    assert (act["kind"], act["replan"], act["primary"]) == ("stuck", True, None)  # the page draws the button under it


def test_a_stuck_task_ranks_above_a_task_that_is_only_stalled(conn, pid):
    stalled = _task(conn, "review", OLD)  # created first
    stuck = _task(conn, "stuck")
    out = next_action.compute(conn, pid)
    assert [s["id"] for s in out["stalled"]] == [stuck, stalled]
    assert stuck in out["action"]["title"] and out["action"]["detail"].endswith("1 more task(s) are stalled.")


def _to_review(f):
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
    tid = f.plan_and_approve_specs(PLAN)[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    return tid


def _notices(f, tid):
    return [t for role, t in f.script.calls if role == "lead" and f"Task {tid} is stuck: its review step failed" in t]


def test_three_failed_test_runs_show_the_stuck_card(build_flow):
    f = build_flow
    tries = []

    async def bad_builder(client, text, tools):
        if text.startswith("Task"):
            tries.append(text)  # a new wrong version each time: an unchanged file commits nothing
            commit_in(client.options.cwd, {"add.py": BAD_ADD + f"# try {len(tries)}\n"}, f"try {len(tries)}")
            await tools.done("done?", [])

    f.script.on["backend-dev"] = bad_builder
    tid = f.plan_and_approve_specs(PLAN)[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.wait_task(tid, "stuck")
    card = f.get("/next").json()["action"]
    assert card["kind"] == "stuck" and tid in card["title"] and "3 failed test runs" in card["detail"]


def _enqueue(f, tid, kind, role, payload):
    with f.c.app.state.flow.conn() as c:
        start_queue.enqueue(c, "demo", tid, kind, role, payload)
        c.commit()


def _repo(f):
    return f.sql("SELECT repo_path FROM project WHERE id = 'demo'")[0]["repo_path"]


def _everything_the_user_or_the_log_can_see(f, tid):
    """The card, the lead's notices, every audit row of the task and the stored last error, as one text."""
    card = f.get("/next").json()["action"]["detail"]
    audit = " ".join(f"{r['action']} {r['detail']}" for r in f.sql(
        "SELECT action, detail FROM audit_event WHERE object_id = ? AND action IN"
        " ('gave up queued start', 'review step failed', 'builder restart failed')", tid))
    return card, " ".join(t for role, t in f.script.calls if role == "lead" and tid in t), audit


def test_a_queued_review_that_raises_marks_the_task_stuck_and_leaves_the_queue(build_api, monkeypatch):
    client, f = build_api(auto_review=False)
    with client:
        tid = _to_review(f)
        f.wait_task(tid, "review")
        flow = f.c.app.state.flow

        async def boom(pid, task_id):
            raise RuntimeError("the reviewer seat is gone")

        monkeypatch.setattr(flow, "start_review", boom)
        _enqueue(f, tid, "review", "reviewer", {})  # no kick: every drain below is one of ours
        for n in (1, 2):  # an error that is not busy counts; the task is still in review after two
            f.c.portal.call(flow.drain_start_queue)
            assert f.task(tid)["status"] == "review"
            assert [r["failures"] for r in f.sql("SELECT failures FROM start_queue")] == [n]
        f.c.portal.call(flow.drain_start_queue)  # the third gives the start up
        f.wait_task(tid, "stuck")
        f.until(lambda: len(_notices(f, tid)) == 1, "one notice")
        assert f.sql("SELECT 1 FROM start_queue") == []  # left the queue
        assert "RuntimeError" in f.get("/next").json()["action"]["detail"]


def test_a_queued_review_with_a_known_fix_is_stuck_at_the_first_refusal(build_api, monkeypatch):
    """A refusal that cannot change (no test command) is not tried three times."""
    from moshpit.gates.errors import GateError
    client, f = build_api(auto_review=False)
    with client:
        tid = _to_review(f)
        f.wait_task(tid, "review")
        flow = f.c.app.state.flow

        async def refuse(pid, task_id):
            raise GateError(409, "NO_TEST_COMMAND", "the project has no test_command")

        monkeypatch.setattr(flow, "start_review", refuse)
        f.c.portal.call(flow.queue_start, "demo", tid, "review", "reviewer")
        f.c.portal.call(flow.drain_start_queue)  # one drain only
        f.wait_task(tid, "stuck")
        f.until(lambda: len(_notices(f, tid)) == 1, "one notice")
        assert f.sql("SELECT 1 FROM start_queue") == []
        assert MISSING in f.get("/next").json()["action"]["detail"]


def test_a_review_start_refused_for_a_reason_that_is_not_busy_after_a_build_is_stuck_at_once(build_api, monkeypatch):
    """The step after a build: a refusal that is not busy goes to the one place a failed review step goes."""
    from moshpit.gates.errors import GateError
    client, f = build_api(auto_review=True)
    with client:
        flow = f.c.app.state.flow

        async def refuse(pid, task_id):
            raise GateError(409, "NO_WORKTREE", f"the worktree {repo}/wt is gone")

        repo = _repo(f)
        monkeypatch.setattr(flow, "start_review", refuse)
        tid = _to_review(f)
        f.wait_task(tid, "stuck")
        f.until(lambda: len(_notices(f, tid)) == 1, "one notice")
        assert f.sql("SELECT 1 FROM start_queue") == []
        card, notice, audit = _everything_the_user_or_the_log_can_see(f, tid)
        assert repo not in card + notice + audit and "<repo>/wt" in card


def _give_up_three_times(f, tid):
    flow = f.c.app.state.flow
    for _ in (1, 2):
        f.c.portal.call(flow.drain_start_queue)
        # the stored last error is cleaned too, not only the card and the notice
        assert "/opt/leakydir" not in f.sql("SELECT last_error FROM start_queue")[0]["last_error"]
    f.c.portal.call(flow.drain_start_queue)
    f.wait_task(tid, "stuck")
    f.until(lambda: any(role == "lead" and tid in t for role, t in f.script.calls), "the lead was told")


def test_a_queued_review_that_gives_up_shows_no_git_stderr_in_the_card_the_notice_or_the_audit_row(build_api, monkeypatch):
    client, f = build_api(auto_review=False)
    with client:
        tid = _to_review(f)
        f.wait_task(tid, "review")
        flow = f.c.app.state.flow

        async def refuse(pid, task_id):
            raise GateError(409, "GIT_FAILED", "git failed: fatal: /opt/leakydir/secret.txt is not a commit")

        monkeypatch.setattr(flow, "start_review", refuse)
        _enqueue(f, tid, "review", "reviewer", {})
        _give_up_three_times(f, tid)
        for sink in _everything_the_user_or_the_log_can_see(f, tid):
            assert "/opt/leakydir" not in sink and "fatal" not in sink
        card, notice, audit = _everything_the_user_or_the_log_can_see(f, tid)
        assert "GIT_FAILED:" not in card and card.startswith("git failed")  # not led by a code


def test_a_queued_review_that_gives_up_shows_the_repo_path_nowhere(build_api, monkeypatch):
    client, f = build_api(auto_review=False)
    with client:
        tid = _to_review(f)
        f.wait_task(tid, "review")
        flow = f.c.app.state.flow
        repo = _repo(f)

        async def refuse(pid, task_id):
            raise GateError(409, "BROKEN", f"cannot read {repo}/src/secret.txt")

        monkeypatch.setattr(flow, "start_review", refuse)
        _enqueue(f, tid, "review", "reviewer", {})
        _give_up_three_times(f, tid)
        card, notice, audit = _everything_the_user_or_the_log_can_see(f, tid)
        assert repo not in card + notice + audit and "<repo>/src/secret.txt" in card


def test_a_builder_restart_that_gives_up_says_so_and_shows_no_repo_path(build_api, monkeypatch):
    client, f = build_api(auto_review=False)
    with client:
        tid = _to_review(f)
        f.wait_task(tid, "review")
        flow = f.c.app.state.flow
        repo = _repo(f)
        with flow.conn() as c:
            c.execute("UPDATE task SET status = 'building' WHERE project_id = 'demo' AND id = ?", (tid,))
            c.commit()

        async def refuse(*a, **k):
            raise RunError(500, "BROKEN", f"cannot start in {repo}/worktree")

        monkeypatch.setattr(flow.get_mgr(), "start_run", refuse)
        _enqueue(f, tid, "builder_restart", "backend-dev", {"prompt": "again", "agent_id": "x"})
        _give_up_three_times(f, tid)
        card, notice, audit = _everything_the_user_or_the_log_can_see(f, tid)
        assert repo not in card + notice + audit
        assert "its builder could not be restarted" in notice and "review step" not in notice
        assert "builder restart failed" in audit and "review step failed" not in audit
        assert "BROKEN" in audit  # the code is kept, separately from the text


def _refuse_start_run(f, monkeypatch, code):
    """A task in review, sent back to its builder, whose restart is refused with the repo path in the message."""
    flow = f.c.app.state.flow
    repo = _repo(f)

    async def refuse(*a, **k):
        raise RunError(500, code, f"cannot start in {repo}/worktree")

    monkeypatch.setattr(flow.get_mgr(), "start_run", refuse)
    return flow, repo


def test_a_refused_builder_restart_stores_a_cleaned_cause_at_park_time(build_api, monkeypatch):
    """The first refusal is parked with one failure counted: the stored last error has no repo path."""
    client, f = build_api(auto_review=False)
    with client:
        tid = _to_review(f)
        f.wait_task(tid, "review")
        flow, repo = _refuse_start_run(f, monkeypatch, "BROKEN")
        assert f.c.portal.call(flow._send_back, "demo", tid, "tests failed") == "builder_queued"
        row = f.sql("SELECT kind, failures, last_error FROM start_queue")[0]
        assert row["kind"] == "builder_restart" and row["failures"] == 1
        assert repo not in row["last_error"] and "<repo>/worktree" in row["last_error"]
        assert "BROKEN:" not in row["last_error"]  # not led by a code


def test_a_builder_restart_refused_with_a_known_fix_is_stuck_at_once_with_a_cleaned_text(build_api, monkeypatch):
    client, f = build_api(auto_review=False)
    with client:
        tid = _to_review(f)
        f.wait_task(tid, "review")
        flow, repo = _refuse_start_run(f, monkeypatch, "NO_WORKTREE")
        f.c.portal.call(flow._send_back, "demo", tid, "tests failed")
        f.wait_task(tid, "stuck")  # at the first refusal, no drain
        f.until(lambda: any(role == "lead" and tid in t and "its builder could not be restarted" in t
                            for role, t in f.script.calls), "the lead was told, in builder words")
        card, notice, audit = _everything_the_user_or_the_log_can_see(f, tid)
        assert repo not in card + notice + audit and "<repo>/worktree" in card
        assert "Bring the worktree folder back, then retry the review" in card and f.sql("SELECT 1 FROM start_queue") == []


def test_the_cause_of_a_failure_falls_back_to_the_code_when_the_project_row_is_gone(build_flow):
    f = build_flow
    flow = f.c.app.state.flow
    assert flow._cause_of("gone", GateError(409, "SOME_CODE", "message with /some/path")) == "SOME_CODE"
    assert flow._queue_cause("gone", RunError(500, "RUN_CODE", "message")) == "RUN_CODE"
    assert flow._cause_of("gone", RuntimeError("x")) == "RuntimeError"


def test_a_second_failure_report_for_a_stuck_task_adds_no_notice_and_no_audit_row(build_flow):
    f = build_flow
    _clear_test_command(f)
    tid = _to_review(f)
    f.wait_task(tid, "stuck")
    f.until(lambda: len(_notices(f, tid)) == 1, "the first notice")
    flow = f.c.app.state.flow
    f.c.portal.call(flow.review_step_failed, "demo", tid, "NO_TEST_COMMAND", "the project has no test_command")
    rows = f.sql("SELECT COUNT(*) AS n FROM audit_event WHERE action = 'review step failed' AND object_id = ?", tid)
    assert rows[0]["n"] == 1 and len(_notices(f, tid)) == 1


def test_a_failure_report_for_a_task_that_moved_on_tells_the_lead_nothing(build_flow, monkeypatch):
    f = build_flow
    flow = f.c.app.state.flow
    mgr = flow.get_mgr()
    started = []

    async def record_start(pid, prompt):
        started.append(prompt)

    monkeypatch.setattr(mgr, "start_lead", record_start)
    with flow.conn() as c:
        tid = tasks.create_task(c, "demo", "Fix the thing", actor_id="t")
        c.execute("UPDATE task SET status = 'done' WHERE id = ?", (tid,))
        c.commit()
    f.c.portal.call(flow.review_step_failed, "demo", tid, "REVIEW_GONE", "the reviewer seat is gone")
    assert f.task(tid)["status"] == "done"  # the task kept its state: nothing moved to stuck
    assert started == []  # so the lead hears nothing: only a real change to stuck earns a notice
    rows = f.sql("SELECT COUNT(*) AS n FROM audit_event WHERE action = 'review step failed' AND object_id = ?", tid)
    assert rows[0]["n"] == 1  # the audit row still records the failure, whatever the task's state is


def test_a_silent_lead_on_a_failed_review_step_leaves_the_discovery_stage_alone(build_flow, monkeypatch):
    f = build_flow
    _clear_test_command(f)
    flow = f.c.app.state.flow
    mgr = flow.get_mgr()

    async def busy(pid, run_id, text):
        raise RunError(409, "TURN_RUNNING", "busy")

    monkeypatch.setattr(mgr, "lead_runs", lambda pid=None: [("demo", "A-01.1")])
    monkeypatch.setattr(mgr, "send_message", busy)
    flow.max_tries, flow.poll_s = 3, 0.001
    gave_up = threading.Event()
    ask = flow._ask_lead

    async def ask_then_signal(pid, text):
        try:
            return await ask(pid, text)
        finally:
            gave_up.set()

    monkeypatch.setattr(flow, "_ask_lead", ask_then_signal)
    tid = _to_review(f)
    f.wait_task(tid, "stuck")
    assert gave_up.wait(10), "the lead was never asked"
    assert f.task(tid)["status"] == "stuck"
    assert f.sql("SELECT lead_silent FROM discovery WHERE project_id = 'demo'")[0]["lead_silent"] == 0
    assert f.sql("SELECT COUNT(*) AS n FROM audit_event WHERE action = 'lead did not answer'")[0]["n"] == 0


def test_a_path_in_the_error_never_reaches_the_card_or_the_lead(build_flow, monkeypatch):
    f = build_flow
    home = str(Path.home())

    def boom(*a, **k):
        raise GateError(409, "SOMETHING", f"it broke at {home}/secret/repo/file.py")

    monkeypatch.setattr("moshpit.flow.checks.run_checks", boom)
    tid = _to_review(f)
    f.wait_task(tid, "stuck")
    f.until(lambda: _notices(f, tid), "notice")
    assert home not in f.get("/next").json()["action"]["detail"]
    assert not [t for t in _notices(f, tid) if home in t]
    assert not f.sql("SELECT 1 FROM audit_event WHERE action = 'review step failed' AND detail LIKE ?", f"%{home}%")


def test_the_helper_scrubs_a_path_whoever_calls_it(build_api):
    client, f = build_api(auto_review=False)
    with client:
        tid = _to_review(f)
        f.wait_task(tid, "review")
        home = str(Path.home())
        f.c.portal.call(f.c.app.state.flow.review_step_failed, "demo", tid, "X", f"broke at {home}/secret/x.py")
        assert home not in f.get("/next").json()["action"]["detail"]
        assert not f.sql("SELECT 1 FROM audit_event WHERE action = 'review step failed' AND detail LIKE ?", f"%{home}%")


@pytest.mark.parametrize("flow_has", ["raises", "no_method"])
def test_a_broken_end_of_run_hook_never_stops_the_run_from_finishing(build_api, caplog, flow_has):
    client, f = build_api(auto_review=False)
    with client:
        async def reviewer(client, text, tools):
            raise RuntimeError("the reviewer process died")

        f.script.on["reviewer"] = reviewer
        tid = _to_review(f)
        f.wait_task(tid, "review")  # the builder is done; from here the run manager gets a flow with a bad hook
        runs = f.c.app.state.runs
        if flow_has == "raises":
            def boom(self, *a):
                raise RuntimeError("hook broke")
            runs.flow = type("F", (), {"on_review_run_ended": boom, "_take_over": lambda *a: None,
                                      "builder_starts": lambda *a: None,
                                      "kept_note_at_launch": lambda *a: None})()
        else:
            runs.flow = type("Bare", (), {"_take_over": lambda *a: None, "builder_starts": lambda *a: None,
                                          "kept_note_at_launch": lambda *a: None})()  # no on_review_run_ended at all
        with caplog.at_level("ERROR", logger="moshpit.runs"):
            f.ok(f.post(f"/tasks/{tid}/review/start"), 201)
            f.until(lambda: "end-of-run hook" in caplog.text, "the failure is logged")
        rid = f.until(lambda: next((json.loads(r["detail"])["run"] for r in f.sql(
            "SELECT detail FROM audit_event WHERE action = 'started review' AND object_id = ?", tid)), None), "started")
        f.until(lambda: f.get(f"/runs/{rid}").json()["status"] == "failed", "the run ended")


def test_a_reviewer_run_that_is_stopped_sticks_the_task_and_says_it_was_stopped(build_api):
    client, f = build_api(auto_review=False)
    with client:
        gate = {}

        async def reviewer(client, text, tools):
            import asyncio
            gate["ev"] = asyncio.Event()
            await gate["ev"].wait()

        f.script.on["reviewer"] = reviewer
        tid = _to_review(f)
        f.wait_task(tid, "review")
        f.ok(f.post(f"/tasks/{tid}/review/start"), 201)
        rid = f.until(lambda: next((json.loads(r["detail"])["run"] for r in f.sql(
            "SELECT detail FROM audit_event WHERE action = 'started review' AND object_id = ?", tid)), None), "started")
        f.until(lambda: "ev" in gate, "the reviewer is running")
        f.ok(f.post(f"/runs/{rid}/stop"), 202)
        f.wait_task(tid, "stuck")
        detail = f.get("/next").json()["action"]["detail"]
        assert "stopped" in detail and "without a report" not in detail


def test_a_deleted_task_in_the_end_of_run_hook_is_logged_not_raised(build_flow, caplog):
    f = build_flow
    flow = f.c.app.state.flow
    with caplog.at_level("ERROR", logger="moshpit.flow.service"):
        f.c.portal.call(flow.on_review_run_ended, "demo", "T-999", "R-1", "crashed")
        f.until(lambda: any(r.name == "moshpit.flow.service" and "T-999" in r.getMessage() for r in caplog.records),
                "logged by the flow, not left to the event loop")


def test_a_reviewer_that_stops_talking_without_a_report_raises_the_unblock_card(build_flow):
    """Already handled by the run manager (nudge, then a stuck gate): pinned here, not new."""
    f = build_flow
    f.c.app.state.runs.idle_nudge = True  # off in the test crew, on in a real one

    async def reviewer(client, text, tools):
        return

    f.script.on["reviewer"] = reviewer
    _to_review(f)
    card = f.until(lambda: (a := f.get("/next").json()["action"])["kind"] == "unblock" and a, "unblock card")
    assert "Reviewer" in card["title"]


def test_a_reviewer_run_that_ends_without_a_report_marks_the_task_stuck(build_flow):
    f = build_flow

    async def reviewer(client, text, tools):
        raise RuntimeError("the reviewer process died")  # the run crashes and no review is reported

    f.script.on["reviewer"] = reviewer
    tid = _to_review(f)
    f.wait_task(tid, "stuck")
    card = f.get("/next").json()["action"]
    assert card["kind"] == "stuck" and "without a report" in card["detail"]
    f.until(lambda: _notices(f, tid), "notice")


def test_a_reviewer_that_reports_and_ends_does_not_get_the_task_stuck(build_flow):
    f = build_flow

    async def reviewer(client, text, tools):
        await tools.review_report("approve", "fine", [])

    f.script.on["reviewer"] = reviewer
    tid = _to_review(f)
    f.until(lambda: f.get(f"/tasks/{tid}/checks").json()["reviews"], "review reported")
    assert f.task(tid)["status"] == "review" and not _notices(f, tid)


def test_the_queue_and_the_notice_agree_on_which_codes_have_a_known_fix(build_flow):
    """One list decides both: a code the queue gives up at its first refusal is a code whose fix text the notice
    adds, and no other. A second list in either place would let them drift."""
    from moshpit.flow import service, start_queue
    f = build_flow
    flow = f.c.app.state.flow
    assert service.KNOWN_FIX_CODES >= {"NO_TEST_COMMAND", "NO_WORKTREE", "NO_AGENT"}
    for code in sorted(service.KNOWN_FIX_CODES) + ["SOME_OTHER_CODE"]:
        known = code in service.KNOWN_FIX_CODES
        with flow.conn() as c:
            start_queue.enqueue(c, "demo", "T-1", "review", "reviewer", {})
            row = start_queue.pending(c)[0]
            gave_up = flow._count_failure(c, row, "boom", code)  # the first failure
            text = flow._known_fix(c, "demo", code)
            start_queue.remove(c, row)
            c.commit()
        assert (gave_up is not None) == known, code
        assert bool(text) == known, code


def test_a_scenario_start_refused_with_a_known_fix_code_is_retried_not_given_up(build_flow):
    """A known-fix code gives a task start up at its first refusal. A scenario start is not a task start: the writer may
    be fixed by the time of the next drain, so even NO_TEST_COMMAND is retried (counted, still queued)."""
    from moshpit.flow import start_queue
    flow = build_flow.c.app.state.flow
    with flow.conn() as c:
        start_queue.enqueue(c, "demo", "item:R-1", "scenarios", "po-agent", {})
        row = start_queue.pending(c)[0]
        assert flow._count_failure(c, row, "boom", "NO_TEST_COMMAND") is None
        assert start_queue.is_queued(c, "demo", "item:R-1", "scenarios")
        assert start_queue.pending(c)[0]["failures"] == 1
