"""The guard check as a CI job: it reads only, and answers a branch without guards before it installs anything."""

import os
import stat
import subprocess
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


def run_step(tmp_path, pick, program, body):
    """The step's shell text as the runner runs it (`bash -e`), with `program` replaced by a stub of `body`."""
    stub = tmp_path / "bin" / program
    stub.parent.mkdir()
    stub.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    env = {"PATH": f"{stub.parent}{os.pathsep}/usr/bin:/bin", "BASE_REF": "main", "PR_NUMBER": "1",
           "RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(tmp_path / "output"),
           "GITHUB_STEP_SUMMARY": str(tmp_path / "summary")}
    run = next(s["run"] for s in JOB["steps"] if pick in s.get("run", ""))
    done = subprocess.run(["bash", "-e", "-c", run], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    read = {name: (tmp_path / name).read_text(encoding="utf-8") if (tmp_path / name).exists() else ""
            for name in ("output", "summary")}
    return done, read["output"], read["summary"]


@pytest.mark.parametrize("code", [0, 1, 2, 3, 137])
def test_the_check_step_ends_with_the_tools_own_code_and_reports_its_lines(tmp_path, code):
    done, _, summary = run_step(tmp_path, "--max-seconds", "uv",
                                f'echo "guard-mutation: said {code}"\necho "other noise"\nexit {code}')

    assert done.returncode == code, done.stdout + done.stderr
    assert f"guard-mutation: said {code}" in summary and "other noise" not in summary


@pytest.mark.parametrize(("body", "output", "says_none"), [
    ("echo 0", "count=0\n", True),
    ("echo 2", "count=2\n", False),
    ("echo broken >&2; exit 2", "count=\n", False),  # not '0', so the full run starts and meets the same error
], ids=["no guard", "two guards", "the count fails"])
def test_only_a_count_of_zero_is_read_as_no_guard(tmp_path, body, output, says_none):
    done, written, summary = run_step(tmp_path, "--count", "python3", body)

    assert done.returncode == 0, done.stdout + done.stderr
    assert written == output
    assert ("No guard added" in summary) is says_none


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
