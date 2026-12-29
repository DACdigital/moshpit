"""The nightly guard check as a CI job: it reads only, and runs on main alone."""

import os
import re
import select
import signal
import stat
import subprocess
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
WF = yaml.safe_load((ROOT / ".github" / "workflows" / "guard-mutation.yml").read_text(encoding="utf-8"))
JOBS = WF["jobs"]
PLAN, PART, RESULT = JOBS["plan"], JOBS["part"], JOBS["guard-mutation"]


def test_it_runs_at_night_and_by_hand_on_main_alone():
    assert set(WF[True]) == {"schedule", "workflow_dispatch"}  # YAML reads a bare `on` as the boolean True
    assert WF[True]["schedule"] == [{"cron": "23 1 * * *"}]
    assert PLAN["if"] == "github.ref == 'refs/heads/main'"
    assert PART["needs"] == "plan" and "always()" not in PART["if"]
    assert RESULT["if"] == "!cancelled() && needs.plan.result == 'success'"  # a cancelled night is checked again
    assert WF["concurrency"] == {"group": "guard-mutation-nightly", "cancel-in-progress": False}


def test_each_job_reads_only_what_it_needs():
    assert WF["permissions"] == {"contents": "read"} and "secrets" not in str(WF)
    assert list(JOBS) == ["plan", "part", "guard-mutation"]
    assert PLAN["permissions"] == {"contents": "read", "actions": "read"}
    assert PART["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert "permissions" not in RESULT
    steps = [step for job in JOBS.values() for step in job["steps"]]
    assert all("${{" not in step.get("run", "") for step in steps)
    assert all(re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", step["uses"]) for step in steps if "uses" in step)


def test_every_job_the_plan_names_runs_at_the_commit_it_checks():
    assert PART["if"] == "needs.plan.outputs.count != '0'"
    assert PART["strategy"] == {"fail-fast": False, "max-parallel": 6,
                                "matrix": {"include": "${{ fromJSON(needs.plan.outputs.matrix) }}"}}
    assert PART["steps"][0]["with"] == {"ref": "${{ matrix.commit }}", "fetch-depth": 0, "persist-credentials": False}
    check, = [step for step in PART["steps"] if step.get("name") == "Guard mutation"]
    assert {k: check["env"][k] for k in ("BASE", "PR_NUMBER", "PART", "PARTS", "GUARD_PATH", "GUARD_TEXT", "TESTS_OF",
                                       "LIMIT")} == {
        "BASE": "${{ matrix.base }}", "PR_NUMBER": "${{ matrix.pr }}", "PART": "${{ matrix.part }}",
        "PARTS": "${{ matrix.of }}", "GUARD_PATH": "${{ matrix.path }}", "GUARD_TEXT": "${{ matrix.text }}",
        "TESTS_OF": "${{ matrix.tests_of }}", "LIMIT": "${{ matrix.seconds }}"}
    assert "continue-on-error" not in str(WF)
    assert RESULT["needs"] == ["plan", "part"]


def test_a_part_keeps_its_caps_its_browser_and_its_report():
    assert PART["timeout-minutes"] == "${{ matrix.minutes }}"  # the plan gives a retried guard more
    runs = "\n".join(step.get("run", "") for step in PART["steps"])
    assert '--max-mutants 20 --max-seconds "$LIMIT"' in runs
    check, = [step for step in PART["steps"] if step.get("name") == "Guard mutation"]
    # every related test file, and test.sh's own 30 minutes must not end a long one first
    assert check["env"]["GUARD_MUTATION_ALL_FILES"] == "1" and check["env"]["TEST_SH_TIMEOUT"] == "9300"
    assert "playwright install chromium" in runs and "--with-deps" not in runs
    assert 'echo "PLAYWRIGHT_BROWSERS_PATH=$PLAYWRIGHT_BROWSERS_PATH" >> "$GITHUB_ENV"' in runs
    assert "p.chromium.launch()" in runs
    upload = PART["steps"][-1]
    assert upload["if"] == "always()" and "actions/upload-artifact@" in upload["uses"]
    assert upload["with"]["name"] == "guard-mutation-part-${{ matrix.id }}"
    assert upload["with"]["path"] == "${{ runner.temp }}/guard.txt" and upload["with"]["overwrite"] is True


def test_the_list_is_built_from_every_report_and_kept_even_when_it_is_not_empty():
    handed, = [s for s in PLAN["steps"] if "upload-artifact@" in s.get("uses", "")]
    assert handed["with"]["name"] == "guard-mutation-plan" and handed["with"]["overwrite"] is True
    taken, download = [s for s in RESULT["steps"] if "download-artifact@" in s.get("uses", "")]
    assert taken["with"] == {"name": "guard-mutation-plan", "path": "plan"}
    assert download["with"] == {"pattern": "guard-mutation-part-*", "path": "reports"}
    assert download["if"] == "needs.plan.outputs.count != '0'"
    upload = RESULT["steps"][-1]
    assert "actions/upload-artifact@" in upload["uses"] and upload["if"] == "always()"
    # a run from a chosen commit may leave commits out, so the next night does not go on from it
    assert upload["with"]["name"] == "${{ inputs.base && 'guard-mutation-list-manual' || 'guard-mutation-list' }}"
    assert upload["with"]["if-no-files-found"] == "error" and upload["with"]["path"] == "${{ runner.temp }}/list"


@pytest.mark.parametrize("code", [0, 1])
def test_the_list_step_shows_the_list_and_ends_with_the_tools_code(tmp_path, code):
    done, _, summary = run_step(tmp_path, "guard_nightly list", "python3",
                                f'mkdir "$RUNNER_TEMP/list"\necho "- one item" > "$RUNNER_TEMP/list/list.md"\nexit {code}')

    assert done.returncode == code, done.stdout + done.stderr
    assert "- one item" in summary


@pytest.mark.parametrize("base", ["", "abc123"])
def test_the_plan_step_hands_on_what_the_tool_says(tmp_path, base):
    done, written, _ = run_step(tmp_path, "guard_nightly plan", "python3", 'echo "said: $*"', BASE=base)

    assert done.returncode == 0, done.stdout + done.stderr
    assert written == f"said: -m tools.guard_nightly plan --base {base} --out {tmp_path}/plan.json\n"


def test_a_plan_that_fails_makes_the_step_red(tmp_path):
    done, written, _ = run_step(tmp_path, "guard_nightly plan", "python3", "echo broken >&2; exit 2", BASE="")

    assert done.returncode == 2 and written == ""


def step_command(tmp_path, pick, program, body, **more):
    """(the shell text of the step that holds `pick`, run as the runner runs it (`bash -e`), its environment), with
    `program` replaced by a stub of `body`."""
    stub = tmp_path / "bin" / program
    stub.parent.mkdir()
    stub.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    env = {"PATH": f"{stub.parent}{os.pathsep}/usr/bin:/bin", "BASE": "c0ffee^1", "PR_NUMBER": "1", "PART": "2",
           "PARTS": "3", "GUARD_PATH": "", "GUARD_TEXT": "", "TESTS_OF": "", "LIMIT": "3000", "RUNNER_TEMP": str(tmp_path),
           "GITHUB_OUTPUT": str(tmp_path / "output"),
           "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"), **more}
    run = next(s["run"] for job in JOBS.values() for s in job["steps"] if pick in s.get("run", ""))
    return ["bash", "-e", "-c", run], env


def run_step(tmp_path, pick, program, body, **more):
    command, env = step_command(tmp_path, pick, program, body, **more)
    done = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    read = {name: (tmp_path / name).read_text(encoding="utf-8") if (tmp_path / name).exists() else ""
            for name in ("output", "summary")}
    return done, read["output"], read["summary"]


@pytest.mark.parametrize("code", [0, 1, 2, 3, 137])
def test_the_check_step_ends_with_the_tools_own_code(tmp_path, code):
    done, _, _ = run_step(tmp_path, "--max-seconds", "uv",
                          f'echo "guard-mutation: PASS said {code}: $*"\nexit {code}')

    assert done.returncode == code, done.stdout + done.stderr
    report = (tmp_path / "guard.txt").read_text(encoding="utf-8")
    assert "--base c0ffee^1 --pr 1 --part 2/3 " in report


def test_a_commit_without_a_pull_request_is_checked_without_one(tmp_path):
    done, _, _ = run_step(tmp_path, "--max-seconds", "uv", 'echo "guard-mutation: PASS said: $*"', PR_NUMBER="")

    assert done.returncode == 0, done.stdout + done.stderr
    assert "--base c0ffee^1 --part 2/3 " in (tmp_path / "guard.txt").read_text(encoding="utf-8")


def test_a_retried_guard_is_named_to_the_tool_as_one_word_each(tmp_path):
    done, _, _ = run_step(tmp_path, "--max-seconds", "uv", 'printf "<%s>" "$@"; echo', BASE="c0ffee",
                          GUARD_PATH="src/a.py", GUARD_TEXT="assert x, 'a b' $(exit 9)", TESTS_OF="abc", LIMIT="9000")

    assert done.returncode == 0, done.stdout + done.stderr
    assert "<--max-seconds><9000><--guard-path><src/a.py><--guard-text><assert x, 'a b' $(exit 9)><--tests-of><abc>" in (
        tmp_path / "guard.txt").read_text(encoding="utf-8")


def test_the_log_shows_a_line_of_the_tool_while_the_tool_still_runs(tmp_path):
    # a job that is cancelled or cut keeps only what had reached its log by then
    os.mkfifo(tmp_path / "go")
    command, env = step_command(tmp_path, "--max-seconds", "uv",
                                'echo "settled: caught a:1"\nread _ < "$RUNNER_TEMP/go"\necho "guard-mutation: PASS"')
    step = subprocess.Popen(command, cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            start_new_session=True)
    try:
        assert select.select([step.stdout], [], [], 30)[0], "nothing reached the log while the tool ran"
        assert os.read(step.stdout.fileno(), 1000) == b"settled: caught a:1\n" and step.poll() is None

        (tmp_path / "go").write_text("\n")

        assert step.wait(timeout=30) == 0
    finally:
        if step.poll() is None:
            os.killpg(step.pid, signal.SIGKILL)
            step.wait()


def test_the_tool_runs_unbuffered_so_a_pipe_holds_nothing_back():
    check, = [step for step in PART["steps"] if step.get("name") == "Guard mutation"]
    assert "uv run python -u -m tools.guard_mutation " in check["run"]


def test_a_tool_that_crashes_makes_the_step_red_and_the_log_shows_why(tmp_path):
    done, _, _ = run_step(tmp_path, "--max-seconds", "uv", 'echo "Traceback: boom" >&2\nexit 1')

    assert done.returncode == 1 and "Traceback: boom" in done.stdout, done.stdout + done.stderr
