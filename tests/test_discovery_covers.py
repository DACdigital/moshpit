"""The first message tells each role what the other one covers: the group names of the other role in the project's own
question bank, so it never gives a subject to a role that does not have it."""

import pytest
import yaml

from moshpit.flow import discovery
from tests.conftest import run_git
from tests.flow_env import make_api
from tests.test_short_messages_prompts import ANALYST_SUBJECTS, ARCHITECT_SUBJECTS


def covered(tmp_path, repo, monkeypatch, ptype="generic", bank=None):
    """role -> what its first message says the other role covers."""
    client, f = make_api(tmp_path, repo, monkeypatch)
    conf = repo / ".moshpit" / "project.yaml"
    conf.write_text(conf.read_text().replace("type: generic", f"type: {ptype}"))
    if bank is not None:
        (repo / ".moshpit" / "discovery" / "question-bank.yaml").write_text(yaml.safe_dump({"types": bank}))
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "--allow-empty", "-m", "bank")
    with client:
        pid = f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)["id"]
        flow = client.app.state.flow
        with flow.conn() as c:
            project = flow.project(c, pid)
            said = {r: flow.discovery_prompt(c, project, r) for r in ("analyst", "architect")}
    return {r: text.split("works in parallel and covers ")[1].split("; do not ask")[0] for r, text in said.items()}


def bank_type(tid, analyst, architect):
    groups = {role: [{"group": g, "questions": [f"{g}?"]} for g in names]
              for role, names in (("analyst", analyst), ("architect", architect))}
    return {"id": tid, "name": tid, "description": tid, **groups}


def test_a_new_project_names_the_groups_of_its_bank(tmp_path, repo, monkeypatch):
    said = covered(tmp_path, repo, monkeypatch)

    assert said["analyst"] == "existing systems, data, access, quality targets, deployment"
    assert said["architect"].endswith("pre-work, budget, privacy")


def test_an_old_bank_keeps_its_own_split(tmp_path, repo, monkeypatch):
    old = [bank_type("generic", ["goal and request", "owner"], ["data", "cost", "privacy"])]

    said = covered(tmp_path, repo, monkeypatch, bank=old)

    assert said == {"analyst": "data, cost, privacy", "architect": "goal and request, owner"}


def test_several_types_give_every_group_once(tmp_path, repo, monkeypatch):
    bank = [bank_type("generic", ["owner"], ["data"]), bank_type("ai", ["owner", "metric"], ["data", "labels\n" + "x" * 80])]

    said = covered(tmp_path, repo, monkeypatch, ptype="[generic, ai]", bank=bank)

    assert said["analyst"] == "data, labels " + "x" * 33
    assert said["architect"] == "owner, metric"


@pytest.mark.parametrize("bank", [[bank_type("generic", [], [])], []], ids=["no groups", "no types"])
def test_a_bank_without_groups_gives_the_fixed_split(tmp_path, repo, monkeypatch, bank):
    said = covered(tmp_path, repo, monkeypatch, bank=bank)

    assert said == {"analyst": ARCHITECT_SUBJECTS, "architect": f"the {ANALYST_SUBJECTS}"}
    if not bank:  # no types: the message carries no question bank at all, not an empty one
        assert discovery.bank_text(repo, "generic", "analyst") == ""
