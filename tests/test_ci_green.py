"""A push to main runs no test again when the merge queue already passed the commit (tools/ci_green.py), and saves the
caches instead. The API answers here are recorded shapes of the runs list."""

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from tools import ci_green

ROOT = Path(__file__).resolve().parents[1]
JOBS = yaml.safe_load((ROOT / ci_green.WORKFLOW).read_text(encoding="utf-8"))["jobs"]
SHA = "2928b30b0f78f5579551b3d914a246020fa1ad40"
REPO = "DACdigital/moshpit"
GREEN = {"id": 51802151058, "event": "merge_group", "status": "completed", "conclusion": "success", "head_sha": SHA,
         "path": ".github/workflows/tests.yml"}


def answer(*runs):
    return 0, json.dumps({"total_count": len(runs), "workflow_runs": list(runs)}), ""


def run(tmp_path, monkeypatch, runner, head=SHA, repo=REPO):
    monkeypatch.setenv("HEAD_SHA", head)
    monkeypatch.setenv("REPO", repo)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert ci_green.main(runner) == 0
    return (tmp_path / "out").read_text(encoding="utf-8")


def test_a_green_queue_run_of_this_commit_is_green(tmp_path, monkeypatch):
    asked = []
    assert run(tmp_path, monkeypatch, lambda argv: asked.append(argv) or answer(GREEN)) == "green=true\n"
    assert asked == [["gh", "api", f"repos/{REPO}/actions/workflows/tests.yml/runs"
                                   f"?head_sha={SHA}&event=merge_group&status=success&per_page=100"]]


@pytest.mark.parametrize("other", [
    {"conclusion": "failure"}, {"conclusion": "cancelled"}, {"status": "in_progress", "conclusion": None}, {"status": "in_progress"},
    {"event": "push"}, {"event": "pull_request"}, {"path": ".github/workflows/audit.yml"}, {"head_sha": "0" * 40},
    {"id": None}], ids=["red", "cancelled", "running", "running, success", "push", "pr", "workflow", "sha", "no id"])
def test_any_other_run_does_not_count(tmp_path, monkeypatch, other):
    assert run(tmp_path, monkeypatch, lambda argv: answer({**GREEN, **other})) == "green=false\n"


@pytest.mark.parametrize("reply", [
    answer(), (1, "", "gh: Resource not accessible by integration (HTTP 403)"), (0, "", ""), (0, "<html>", ""),
    (0, "[]", ""), (0, "null", ""), (0, '{"workflow_runs": 3}', ""), (0, '{"workflow_runs": [3]}', ""),
    (0, "[" * 100000, ""), (1, *answer(GREEN)[1:])],
    ids=["none", "403", "empty", "html", "list", "null", "not a list", "not a run", "too deep", "exit 1"])
def test_no_run_or_no_usable_answer_is_not_green(tmp_path, monkeypatch, reply):
    assert run(tmp_path, monkeypatch, lambda argv: reply) == "green=false\n"


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired("gh", 60), FileNotFoundError("gh")],
                         ids=["time out", "no gh"])
def test_a_question_that_cannot_be_asked_is_not_green(tmp_path, monkeypatch, error):
    def fail(argv):
        raise error

    assert run(tmp_path, monkeypatch, fail) == "green=false\n"


@pytest.mark.parametrize(("head", "repo"), [("main", REPO), ("", REPO), (SHA, "a b/c"), (SHA, "")],
                         ids=["ref", "no sha", "bad repo", "no repo"])
def test_values_that_are_not_a_sha_and_a_repo_ask_nothing(tmp_path, monkeypatch, head, repo):
    asked = []
    assert run(tmp_path, monkeypatch, lambda argv: asked.append(argv) or answer(GREEN), head, repo) == "green=false\n"
    assert not asked


def test_the_deciding_job_runs_on_a_push_only_and_cannot_turn_the_run_red():
    job = JOBS["queue-run"]
    assert job["if"] == "github.event_name == 'push'" and job["continue-on-error"] is True
    assert "needs" not in job and "permissions" not in job
    assert all(s["continue-on-error"] is True and s["timeout-minutes"] < job["timeout-minutes"] for s in job["steps"])
    ask = job["steps"][-1]
    assert ask["run"] == "python3 -m tools.ci_green" and ask["env"]["HEAD_SHA"] == "${{ github.sha }}"
    assert job["outputs"] == {"green": f"${{{{ steps.{ask['id']}.outputs.green }}}}"}


def test_every_test_job_is_skipped_for_a_passed_commit_and_only_then():
    for name in ("pytest-part", "pytest", "git-matrix-part", "git-matrix"):
        assert "queue-run" in JOBS[name]["needs"], name
        assert "needs.queue-run.outputs.green != 'true'" in " ".join(JOBS[name]["if"].split()), name


@pytest.mark.parametrize(("cache_job", "test_job"), [("save-caches", "pytest-part"),
                                                     ("save-caches-git-matrix", "git-matrix-part")])
def test_a_cache_job_saves_every_cache_of_its_test_job_the_same_way(cache_job, test_job):
    saver, tests = JOBS[cache_job], JOBS[test_job]
    assert saver["needs"] == ["queue-run"] and saver["if"] == "needs.queue-run.outputs.green == 'true'"
    assert saver["runs-on"] == tests["runs-on"]
    assert saver.get("container", {}).get("image") == tests.get("container", {}).get("image")

    def caching(job):
        return [(s["uses"], {k: v for k, v in s.get("with", {}).items() if k != "fetch-depth"}) for s in job["steps"]
                if s.get("uses", "").startswith(("astral-sh/setup-uv", "actions/setup-node", "actions/cache"))]

    assert caching(saver) == caching(tests) and len(caching(saver)) == 3
    scripts = "\n".join(s.get("run", "") for s in saver["steps"])
    assert all(c in scripts for c in ("uv sync --locked", "npm ci", "playwright install chromium"))  # what is cached
    apt = [[line for s in job["steps"] for line in s.get("run", "").splitlines() if line.startswith("apt-get install -y git ca")]
           for job in (saver, tests)]
    assert apt[0] == apt[1]
