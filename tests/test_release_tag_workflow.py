"""The tag job in the tests workflow: it runs on a push to main only, after every test job, with the one write permission.

The workflow file is read as data. These tests pin what keeps the write token away from pull requests and forks."""

import re
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
CHECKOUT = re.compile(r"actions/checkout@[0-9a-f]{40}( |$)")
NOT_ON_PUSH = ("github.event_name == 'pull_request'",
               "github.event_name == 'pull_request' || github.event_name == 'merge_group'")


def load(name="tests.yml"):
    data = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    data["triggers"] = data.get("on", data.get(True))  # YAML reads a bare `on` as the boolean True
    return data


@pytest.fixture(scope="module")
def wf():
    return load()


@pytest.fixture(scope="module")
def job(wf):
    assert "release-tag" in wf["jobs"], "the tests workflow has no release-tag job"
    return wf["jobs"]["release-tag"]


def test_no_separate_workflow_reads_the_result_of_another(wf):
    # workflow_run runs with a write token on the result of any workflow, including one started by a fork
    for path in WORKFLOWS.glob("*.yml"):
        triggers = load(path.name)["triggers"]
        assert "workflow_run" not in triggers, path.name
        assert "pull_request_target" not in triggers, path.name
    assert not (WORKFLOWS / "release-tag.yml").exists()


def test_the_job_runs_on_a_push_to_main_only(job):
    cond = " ".join(str(job["if"]).split())
    assert cond.startswith("!cancelled() && github.event_name == 'push' && github.ref == 'refs/heads/main' && ")
    assert "||" not in cond


def test_the_workflow_triggers_still_include_pull_requests_but_the_job_is_not_one_of_them(wf, job):
    assert "pull_request" in wf["triggers"] and "push" in wf["triggers"]
    assert "pull_request" not in str(job["if"])


def test_the_job_waits_for_every_job_that_runs_on_a_push(wf, job):
    on_push = {n for n, j in wf["jobs"].items()
               if n != "release-tag" and "github.event_name == 'pull_request' &&" not in " ".join(str(j.get("if", "")).split())
               and str(j.get("if", "")) not in NOT_ON_PUSH}
    needs = job["needs"]
    needs = {needs} if isinstance(needs, str) else set(needs)
    assert on_push and needs == on_push


def test_the_job_does_not_run_when_a_needed_job_failed(job):
    # `!cancelled()` replaces the default success(), so the condition has to ask for each need's success itself
    cond = " ".join(str(job["if"]).split())
    assert "always()" not in cond and "||" not in cond
    assert set(cond.split(" && ")[3:]) == {f"needs.{name}.result == 'success'" for name in job["needs"]}


def test_the_workflow_can_only_read_and_the_tag_job_alone_can_write(wf, job):
    assert wf["permissions"] == {"contents": "read"}
    assert job["permissions"] == {"contents": "write"}
    for name, other in wf["jobs"].items():
        if name != "release-tag":
            assert "write" not in str(other.get("permissions", "")), name


def test_two_merges_close_together_do_not_race(job):
    assert job["concurrency"] == {"group": "release-tag", "cancel-in-progress": False}


def test_the_job_uses_only_the_pinned_checkout_and_never_pr_code(job):
    uses = [s["uses"] for s in job["steps"] if "uses" in s]
    assert len(uses) == 1 and CHECKOUT.match(uses[0])
    checkout = next(s for s in job["steps"] if "uses" in s)
    assert checkout["with"]["persist-credentials"] is False
    assert checkout["with"]["fetch-depth"] == 0
    assert "ref" not in checkout["with"]


def test_no_event_text_is_pasted_into_a_script(job):
    for step in job["steps"]:
        assert "${{" not in step.get("run", ""), step
    tag = next(s for s in job["steps"] if "run" in s)
    assert tag["run"].strip() == "python3 tools/release_tag.py"
    assert tag["env"]["HEAD_SHA"] == "${{ github.sha }}"
    assert tag["env"]["GH_TOKEN"] == "${{ github.token }}"
