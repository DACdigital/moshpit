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
JOBS = WF["jobs"]
PICK, PART, RESULT = JOBS["pick"], JOBS["part"], JOBS["guard-mutation"]


def test_the_jobs_read_only_and_run_for_pull_requests_alone():
    assert WF[True] == {"pull_request": None}  # YAML reads a bare `on` as the boolean True
    assert WF["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert list(JOBS) == ["pick", "part", "guard-mutation"] and "secrets" not in str(WF)
    assert all("permissions" not in job for job in JOBS.values())
    assert all("${{" not in step.get("run", "") for job in JOBS.values() for step in job["steps"])


def test_nothing_is_installed_without_a_guard_and_every_part_the_pick_names_runs():
    assert [step.get("id") for step in PICK["steps"]] == [None, "guards"]
    assert "actions/checkout@" in PICK["steps"][0]["uses"] and "--pick" in PICK["steps"][1]["run"]
    assert PART["needs"] == "pick" and PART["if"] == "needs.pick.outputs.count != '0'"
    assert PART["strategy"] == {"fail-fast": False, "matrix": {"part": "${{ fromJSON(needs.pick.outputs.parts) }}"}}
    check = PART["steps"][-1]
    assert check["env"]["PART"] == "${{ matrix.part }}" and check["env"]["PARTS"] == "${{ needs.pick.outputs.of }}"
    assert '--part "$PART/$PARTS"' in check["run"]
    assert "continue-on-error" not in str(WF)
    assert RESULT["needs"] == ["pick", "part"] and RESULT["if"] == "always()"


@pytest.mark.parametrize(("pick", "count", "parts", "green"), [
    ("success", "0", "skipped", True),
    ("success", "5", "success", True),
    ("success", "5", "failure", False),
    ("success", "5", "cancelled", False),
    ("success", "5", "skipped", False),
    ("failure", "", "skipped", False),
    ("cancelled", "0", "skipped", False),
], ids=["no guard", "all parts passed", "a part is red", "a part was cancelled", "the parts did not run",
        "the pick failed", "the pick was cancelled"])
def test_the_result_is_green_only_when_every_part_ran_and_passed(pick, count, parts, green):
    env = {"PATH": "/usr/bin:/bin", "PICK": pick, "COUNT": count, "PARTS": parts}
    done = subprocess.run(["bash", "-e", "-c", RESULT["steps"][0]["run"]], env=env, capture_output=True, text=True,
                          timeout=60)

    assert (done.returncode == 0) is green, done.stdout + done.stderr


def run_step(tmp_path, pick, program, body):
    """The step's shell text as the runner runs it (`bash -e`), with `program` replaced by a stub of `body`."""
    stub = tmp_path / "bin" / program
    stub.parent.mkdir()
    stub.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    env = {"PATH": f"{stub.parent}{os.pathsep}/usr/bin:/bin", "BASE_REF": "main", "PR_NUMBER": "1",
           "PART": "2", "PARTS": "3", "RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(tmp_path / "output"),
           "GITHUB_STEP_SUMMARY": str(tmp_path / "summary")}
    run = next(s["run"] for job in JOBS.values() for s in job["steps"] if pick in s.get("run", ""))
    done = subprocess.run(["bash", "-e", "-c", run], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    read = {name: (tmp_path / name).read_text(encoding="utf-8") if (tmp_path / name).exists() else ""
            for name in ("output", "summary")}
    return done, read["output"], read["summary"]


@pytest.mark.parametrize("code", [0, 1, 2, 3, 137])
def test_the_check_step_ends_with_the_tools_own_code_and_reports_its_lines(tmp_path, code):
    done, _, summary = run_step(tmp_path, "--max-seconds", "uv",
                                f'echo "guard-mutation: said {code}: $*"\necho "other noise"\nexit {code}')

    assert done.returncode == code, done.stdout + done.stderr
    assert "part 2 of 3" in summary and "--part 2/3 " in summary
    assert f"guard-mutation: said {code}" in summary and "other noise" not in summary


@pytest.mark.parametrize(("body", "ok", "says_none"), [
    ('printf "count=0\\nof=0\\nparts=[]\\n"', True, True),
    ('printf "count=20\\nof=6\\nparts=[1, 2, 3, 4, 5, 6]\\n"', True, False),
    ("echo broken >&2; exit 2", False, False),
], ids=["no guard", "twenty guards", "the pick fails"])
def test_the_pick_step_hands_on_what_the_tool_says_and_fails_with_it(tmp_path, body, ok, says_none):
    done, written, summary = run_step(tmp_path, "--pick", "python3", body)

    assert (done.returncode == 0) is ok, done.stdout + done.stderr
    assert written == (done.stdout.split("## ")[0] if ok else "")
    assert ("No guard added" in summary) is says_none


@pytest.mark.parametrize(("head", "picked"), [
    ("def f(a):\n    return a\n", ["count=0", "of=0", "parts=[]"]),
    ("def f(a):\n    assert a\n    if a < 0:\n        raise ValueError\n    return a\n", ["count=2", "of=1", "parts=[1]"]),
    ("def f(a):\n" + "    assert a\n" * 4, ["count=4", "of=2", "parts=[1, 2]"]),
    ("def f(a):\n" + "    assert a\n" * 40, ["count=40", "of=6", "parts=[1, 2, 3, 4, 5, 6]"]),
    ("def f(:\n", ["count=1", "of=1", "parts=[1]"]),  # a file that does not parse has to reach a part, which says so
], ids=["none", "two", "four", "forty", "does not parse"])
def test_pick_splits_by_how_many_places_the_parts_have_to_look_at(tmp_path, capsys, head, picked):
    run_git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "calc.py").write_text("def f(a):\n    return a + 0\n")
    run_git(tmp_path, "add", ".")
    run_git(tmp_path, "commit", "-q", "-m", "base")
    (tmp_path / "src" / "calc.py").write_text(head)

    assert guard_mutation.main(["--repo", str(tmp_path), "--base", "main", "--pick"]) == 0

    assert capsys.readouterr().out.splitlines() == picked
