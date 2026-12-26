"""An autonomous project that starts empty, with no test command anywhere, gets from the first Discovery message to a
merged task."""

import re

from moshpit.template import write_template

from tests.conftest import run_git
from tests.flow_env import GOOD_ADD, PLAN, _analyst_script, _architect_script, _designer_script, builder, make_api


async def lead(client, text, tools):
    if "Discovery verdict" in text:
        await tools.verdict_write(True, "Small and clear.", ["Floats later"])
    for approval_id in sorted(set(re.findall(r"\bAP-\d+\b", text))):
        await tools.decide(approval_id, "approve", "Inside the goal of the brief.", True)


async def planner(client, text, tools):
    await tools.plan_write(PLAN)


async def reviewer(client, text, tools):
    await tools.review_report("approve", "ok", [])


def empty_project(repo):
    """The template as `init` writes it: no test command."""
    write_template(repo, "Demo", "demo")
    p = repo / ".moshpit" / "project.yaml"
    p.write_text(p.read_text() + "acceptance: false\n")
    run_git(repo, "commit", "-qam", "an empty project")


def test_a_project_that_starts_empty_merges_its_first_task(tmp_path, repo, monkeypatch):
    monkeypatch.setattr("moshpit.flow.autopilot.AUTOPILOT", True)
    empty_project(repo)
    client, f = make_api(tmp_path, repo, monkeypatch, dispatch_auto=True, existing_project=True, auto_merge_request=True)
    client.app.state.runs.gate.flow = client.app.state.flow  # as in the server; the harness builds its own gate
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.script.on.update({"analyst": _analyst_script, "architect": _architect_script, "lead": lead,
                            "designer": _designer_script, "planner": planner, "reviewer": reviewer,
                            "backend-dev": builder({"add.py": GOOD_ADD})})
        f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "autonomous"}))
        f.ok(f.post("/discovery/messages", {"text": "A tiny add function."}), 202)

        f.until(lambda: f.sql("SELECT id FROM task WHERE status IN ('done', 'stuck')"), "a merged or a stuck task",
                wait_s=90)
        card = f.ok(f.get("/next"))["action"]
        assert f.sql("SELECT status FROM task") == [{"status": "done"}], f"no task was merged: {card}"
