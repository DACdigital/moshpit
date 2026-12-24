"""The guard check as a CI job: it reads only, and answers a branch without guards before it installs anything."""

from pathlib import Path

import pytest
import yaml

from tests.conftest import run_git
from tools import guard_mutation

ROOT = Path(__file__).resolve().parents[1]
WF = yaml.safe_load((ROOT / ".github" / "workflows" / "guard-mutation.yml").read_text(encoding="utf-8"))
JOB = WF["jobs"]["guard-mutation"]


def test_the_job_reads_only_and_runs_for_pull_requests_alone():
    assert WF[True] == {"pull_request": None}  # YAML reads a bare `on` as the boolean True
    assert WF["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert "permissions" not in JOB and "secrets" not in str(WF)
    assert all("${{" not in step.get("run", "") for step in JOB["steps"])


def test_everything_that_installs_waits_for_the_count_of_guards():
    ids = [step.get("id") for step in JOB["steps"]]
    count = ids.index("guards")
    assert "--count" in JOB["steps"][count]["run"]
    assert [step.get("name", step.get("uses")) for step in JOB["steps"][:count]] == [
        step.get("uses") for step in JOB["steps"][:count] if "actions/checkout@" in step.get("uses", "")]
    assert all(step["if"] == "steps.guards.outputs.count != '0'" for step in JOB["steps"][count + 1:])


def test_the_report_goes_to_the_job_summary():
    run = next(s["run"] for s in JOB["steps"] if "--max-seconds" in s.get("run", ""))
    assert "GITHUB_STEP_SUMMARY" in run and 'exit "$status"' in run


@pytest.mark.parametrize(("head", "count"), [
    ("def f(a):\n    return a\n", "0"),
    ("def f(a):\n    assert a\n    if a < 0:\n        raise ValueError\n    return a\n", "2"),
    ("def f(:\n", "1"),  # a file that does not parse has to reach the full run, which says so
])
def test_count_answers_how_many_places_the_full_run_has_to_look_at(tmp_path, capsys, head, count):
    run_git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "calc.py").write_text("def f(a):\n    return a + 0\n")
    run_git(tmp_path, "add", ".")
    run_git(tmp_path, "commit", "-q", "-m", "base")
    (tmp_path / "src" / "calc.py").write_text(head)

    assert guard_mutation.main(["--repo", str(tmp_path), "--base", "main", "--count"]) == 0

    assert capsys.readouterr().out.splitlines()[-1] == count
