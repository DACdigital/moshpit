"""An autonomous project that starts empty, with no test command anywhere, gets to a merged task with one step of a
person: accepting the test command the architect named in Discovery."""

import asyncio
import re

import pytest

from moshpit import commands, sandbox, setup_guard, stops
from moshpit.commands import ARCHITECT
from moshpit.gates import tasks
from moshpit.flow import retry
from moshpit.integrations import config
from moshpit.template import write_template
from tests.command_store import offer_setting
from tests.conftest import run_git
from tests.flow_env import (ARCH, ESTIMATE, GOOD_ADD, PLAN, _analyst_script, _designer_script, builder, make_api)
from tests.test_command_routes import LOCAL, OWN
from tests.waiting import until_async

NAMED = "python3 add.py"
PROJECT = ".moshpit/project.yaml"


async def architect(client, text, tools):
    if text.startswith("Discovery for project"):
        for key, value in ARCH.items():
            await tools.architecture_update(key, value, True, NAMED if key == "decisions" else None)
        await tools.estimate_write(ESTIMATE)
        await tools.discovery_ready("architecture done")
    elif text.startswith("Challenge round"):
        await tools.challenge_write("The brief is testable.", "ok")


async def lead(client, text, tools):
    if "Discovery verdict" in text:
        await tools.verdict_write(True, "Small and clear.", ["Floats later"])
    for approval_id in sorted(set(re.findall(r"\bAP-\d+\b", text))):
        await tools.approval_read(approval_id)  # the Discovery gate is signed only after this read
        await tools.decide(approval_id, "approve", "Inside the goal of the brief.", True)


async def planner(client, text, tools):
    await tools.plan_write(PLAN)


async def reviewer(client, text, tools):
    await tools.review_report("approve", "ok", [])


@pytest.fixture
def empty(tmp_path, repo, monkeypatch):
    """A project as `init` writes it, autonomous, with a scripted crew."""
    monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", True)
    write_template(repo, "Demo", "demo")
    p = repo / PROJECT
    p.write_text(p.read_text() + "acceptance: false\n")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "an empty project")
    client, f = make_api(tmp_path, repo, monkeypatch, dispatch_auto=True, existing_project=True, auto_merge_request=True)
    client.app.state.runs.gate.flow = client.app.state.flow  # as in the server; the harness builds its own gate
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.script.on.update({"analyst": _analyst_script, "architect": architect, "lead": lead,
                            "designer": _designer_script, "planner": planner, "reviewer": reviewer,
                            "backend-dev": builder({"add.py": GOOD_ADD})})
        f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "autonomous"}))
        yield f


def proposed(f) -> dict:
    with f.c.app.state.flow.conn() as c:
        return next((p for p in commands.pending(c, "demo") if (p["name"], p["reason"]) == ("test", ARCHITECT)), None)


def accept(f, **body):
    """The person's one click, from moshpit's own page. On the running client: what the click starts goes on there."""
    return f.c.post(f"{LOCAL}{f.p}/commands/adopt", headers=OWN,
                    json={"name": "test", "sha256": proposed(f)["sha256"], "unasked": True, **body})


def merged(f) -> None:
    f.until(lambda: f.sql("SELECT id FROM task WHERE status = 'done'"), "a merged task", wait_s=90)


def in_main(f) -> str:
    return run_git(f.repo, "show", f"main:{PROJECT}")


def test_the_named_command_accepted_before_build_is_the_one_step_of_a_person(empty):
    f = empty
    f.ok(f.post("/discovery/messages", {"text": "A tiny add function."}), 202)
    f.until(lambda: proposed(f), "the command the architect named")
    before = in_main(f)
    f.ok(accept(f))
    assert in_main(f) == before + f'\ntest_command: "{NAMED}"'
    assert run_git(f.repo, "status", "--porcelain", "--", PROJECT) == ""  # committed, not only written
    merged(f)
    assert f.sql("SELECT id FROM approval WHERE decider_kind = 'human'") == []


def test_a_task_stuck_for_the_missing_accept_goes_on_after_it(empty):
    f = empty
    f.ok(f.post("/discovery/messages", {"text": "A tiny add function."}), 202)
    f.until(lambda: f.sql("SELECT id FROM task WHERE status = 'stuck'"), "a task stuck for the missing command", wait_s=90)
    f.ok(accept(f))
    merged(f)


KERNEL = setup_guard.refusal() if sandbox.available()[0] else sandbox.available()[1]


@pytest.mark.skipif(KERNEL is not None, reason=str(KERNEL))
def test_a_task_still_stuck_because_setup_waited_goes_on_after_the_yes_to_setup(empty):
    f = empty
    stuck(f)
    db_do(f, lambda c: offer_setting(c, "setup", "true", pid="demo"))
    f.ok(accept(f))  # the retry is refused: setup still waits
    assert untouched(f)
    with f.c.app.state.flow.conn() as c:
        sha256 = next(p["sha256"] for p in commands.pending(c, "demo") if p["name"] == "setup")
    f.ok(f.c.post(f"{LOCAL}{f.p}/commands/adopt", headers=OWN, json={"name": "setup", "sha256": sha256}))
    merged(f)


def stuck(f) -> None:
    f.ok(f.post("/discovery/messages", {"text": "A tiny add function."}), 202)
    f.until(lambda: f.sql("SELECT id FROM task WHERE status = 'stuck'"), "a task stuck for the missing command", wait_s=90)


def db_do(f, *steps) -> None:
    with f.c.app.state.flow.conn() as c:
        for step in steps:
            step(c)
        c.commit()


def untouched(f) -> bool:
    return (f.sql("SELECT status FROM task WHERE id = 'T-1'")[0]["status"] == "stuck"
            and not f.sql("SELECT id FROM audit_event WHERE action = 'review retried'"))


def set_paused(at: str | None):
    return lambda c: c.execute("INSERT INTO dispatch_state (project_id, paused_at) VALUES ('demo', ?)"
                               " ON CONFLICT(project_id) DO UPDATE SET paused_at = excluded.paused_at", (at,))


HOLDS = {"the project is stopped": (lambda c: stops.stop(c, "demo", stops.PROJECT), lambda c: stops.lift(c, "demo")),
         "dispatch is paused": (set_paused("2026-12-26T00:00:00+00:00"), set_paused(None))}


@pytest.mark.parametrize("hold, lift", HOLDS.values(), ids=HOLDS)
def test_the_accept_starts_nothing_while_a_hold_is_on_and_the_task_goes_on_when_it_lifts(empty, hold, lift):
    f = empty
    stuck(f)
    db_do(f, hold)
    f.ok(accept(f))
    f.until(lambda: f.sql("SELECT step FROM held_step WHERE step = 'retry_after_accept'"), "the kept step")
    assert untouched(f)
    db_do(f, lift)
    f.c.app.state.flow.dispatch_resumed()
    merged(f)
    with f.c.app.state.flow.conn() as c:
        assert retry.lead_retries(c, "demo", "T-1") == 0  # moshpit's own retry is not one of the lead's


def test_a_task_the_person_stopped_is_not_started_by_the_accept(empty):
    f = empty
    stuck(f)
    db_do(f, lambda c: stops.stop_work(c, "demo", "T-1"))
    f.ok(accept(f))
    f.until(lambda: f.sql("SELECT step FROM held_step WHERE step = 'retry_after_accept'"), "the kept step")
    assert untouched(f)


def test_the_accept_runs_nothing_while_a_push_key_cannot_be_told(empty):
    f = empty
    stuck(f)
    flow = f.c.app.state.flow
    settings = f.c.app.state.runs.data_dir / config.FILE
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        await asyncio.sleep(0.05)

    flow.get_mgr()._sleep = sleep
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text("other: {push: oops}\n")
    f.ok(accept(f))
    f.until(lambda: actions(f, "review retried") and waits, "the retried step that waits for the key")
    assert reviews(f) == []
    assert f.sql("SELECT status FROM task WHERE id = 'T-1'")[0]["status"] == "review"
    settings.write_text("other: {push: {}}\n")
    merged(f)


def back_in_review(c) -> None:
    for to in ("building", "review"):
        tasks.apply_transition(c, "demo", "T-1", to, actor_type="moshpit", actor_id="moshpit", note="again",
                               via="retry review")


def marked(f) -> bool:
    with f.c.app.state.flow.conn() as c:
        return retry.stuck_for_no_command(c, "demo", "T-1")


def test_a_task_that_is_stuck_for_something_else_by_now_is_left(empty):
    f = empty
    stuck(f)
    assert marked(f)
    db_do(f, back_in_review)
    f.c.portal.call(f.c.app.state.flow.review_step_failed, "demo", "T-1", "CONFLICT", "a conflict", "merge_request")
    assert not marked(f)


def test_a_task_that_another_step_stuck_without_a_command_is_left(empty):
    f = empty
    stuck(f)
    db_do(f, back_in_review)
    f.c.portal.call(f.c.app.state.flow.review_step_failed, "demo", "T-1", "NO_TEST_COMMAND", "no builder",
                    "builder_restart")
    assert not marked(f)


def test_a_task_stuck_for_another_command_is_left(empty):
    f = empty
    stuck(f)
    db_do(f, back_in_review, lambda c: commands.set(c, "demo", "test", ["python3", "add.py"], by="local"))
    f.c.portal.call(f.c.app.state.flow.review_step_failed, "demo", "T-1", "COMMAND_NOT_ACCEPTED", "the setup command")
    assert not marked(f)


def actions(f, action: str) -> list:
    return f.sql("SELECT id FROM audit_event WHERE action = ?", action)


def reviews(f) -> list:
    return f.sql("SELECT r.id FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
                 " WHERE a.role_id = 'reviewer'")


def test_a_kill_during_the_retried_checks_keeps_the_reviewer_from_starting(empty):
    f = empty
    stuck(f)
    f.ok(accept(f, line="sleep 3"))  # the checks take long enough for the person to press Kill
    f.until(lambda: actions(f, "review retried"), "the retry")
    db_do(f, lambda c: stops.stop(c, "demo", stops.PROJECT))
    f.until(lambda: actions(f, "review not started") or reviews(f), "the end of the checks", wait_s=60)
    assert reviews(f) == []


def test_a_step_replayed_while_a_persons_request_is_open_is_still_moshpits_own(empty):
    f = empty
    stuck(f)
    db_do(f, set_paused("2026-12-26T00:00:00+00:00"))
    f.ok(accept(f, line="sleep 3"))
    f.until(lambda: f.sql("SELECT step FROM held_step WHERE step = 'retry_after_accept'"), "the kept step")
    db_do(f, set_paused(None))

    async def replay():
        with stops.by_person():
            await f.c.app.state.flow.retry_after_accept("demo", "T-1")
            db_do(f, lambda c: stops.stop(c, "demo", stops.PROJECT))
            await until_async(lambda: actions(f, "review not started") or reviews(f), "the end of the checks", wait_s=60)

    f.c.portal.call(replay)
    assert reviews(f) == []


def test_a_kept_step_of_a_task_that_moved_on_does_nothing(empty):
    f = empty
    stuck(f)
    db_do(f, set_paused("2026-12-26T00:00:00+00:00"))
    f.ok(accept(f))
    f.until(lambda: f.sql("SELECT step FROM held_step WHERE step = 'retry_after_accept'"), "the kept step")
    db_do(f, back_in_review)
    f.c.portal.call(f.c.app.state.flow.review_step_failed, "demo", "T-1", "CONFLICT", "a conflict", "merge_request")
    db_do(f, set_paused(None))
    f.c.app.state.flow.dispatch_resumed()
    f.until(lambda: not f.sql("SELECT step FROM held_step WHERE step = 'retry_after_accept'"), "the step is done with")
    assert untouched(f)
