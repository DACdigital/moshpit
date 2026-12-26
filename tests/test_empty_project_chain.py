"""An autonomous project that starts empty, with no test command anywhere, gets to a merged task with one step of a
person: accepting the test command the architect named in Discovery."""

import re

import pytest

from moshpit import commands
from moshpit.template import write_template
from tests.conftest import run_git
from tests.flow_env import (ARCH, ESTIMATE, GOOD_ADD, PLAN, _analyst_script, _designer_script, builder, make_api)
from tests.test_command_routes import LOCAL, OWN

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
        return next((p for p in commands.pending(c, "demo") if p["name"] == "test"), None)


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
