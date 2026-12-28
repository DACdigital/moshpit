"""The guard check as a CI job: it reads only, and answers a branch without guards before it installs anything."""

import os
import select
import signal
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
    # YAML reads a bare `on` as the boolean True; `edited` is the event of a new base
    assert WF[True] == {"pull_request": {"types": ["opened", "synchronize", "reopened", "edited"]}}
    for job in (PICK, RESULT):  # into main only; an edit counts when it moves the base. The parts follow the pick job
        assert "github.base_ref == 'main' && (github.event.action != 'edited' || github.event.changes.base)" in job["if"]
    assert PART["needs"] == "pick" and "always()" not in PART["if"]
    # an edit that leaves the base alone cancels no run, and its skipped result has not the name of a real one
    assert "format('-edit-{0}', github.run_id)" in WF["concurrency"]["group"]
    off = "(github.base_ref != 'main' || github.event.action == 'edited' && !github.event.changes.base)"
    assert off + " && 'guard-mutation (not run)' || 'guard-mutation'" in " ".join(RESULT["name"].split())
    assert WF["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert list(JOBS) == ["pick", "part", "guard-mutation"] and "secrets" not in str(WF)
    assert all("permissions" not in job for job in JOBS.values())
    assert all("${{" not in step.get("run", "") for job in JOBS.values() for step in job["steps"])


def test_nothing_is_installed_without_a_guard_and_every_part_the_pick_names_runs():
    assert [step.get("id") for step in PICK["steps"]] == [None, "guards"]
    assert "actions/checkout@" in PICK["steps"][0]["uses"] and "--pick" in PICK["steps"][1]["run"]
    assert PART["needs"] == "pick" and PART["if"] == "needs.pick.outputs.count != '0'"
    assert PART["strategy"] == {"fail-fast": False, "max-parallel": 3,
                                "matrix": {"part": "${{ fromJSON(needs.pick.outputs.parts) }}"}}
    check, = [step for step in PART["steps"] if step.get("name") == "Guard mutation"]
    assert check["env"]["PART"] == "${{ matrix.part }}" and check["env"]["PARTS"] == "${{ needs.pick.outputs.of }}"
    assert '--part "$PART/$PARTS"' in check["run"]
    assert "continue-on-error" not in str(WF)
    assert RESULT["needs"] == ["pick", "part"] and RESULT["if"].startswith("always() && ")


def test_a_part_keeps_its_caps_its_browser_and_its_report():
    assert PART["timeout-minutes"] == 40
    runs = "\n".join(step.get("run", "") for step in PART["steps"])
    assert "--max-mutants 50 --max-seconds 1500" in runs
    assert "playwright install chromium" in runs and "--with-deps" not in runs
    assert 'echo "PLAYWRIGHT_BROWSERS_PATH=$PLAYWRIGHT_BROWSERS_PATH" >> "$GITHUB_ENV"' in runs
    assert "p.chromium.launch()" in runs
    upload = PART["steps"][-1]
    assert upload["if"] == "always()" and "actions/upload-artifact@" in upload["uses"]
    assert upload["with"]["name"] == "guard-mutation-part-${{ matrix.part }}" and upload["with"]["overwrite"] is True
    assert upload["with"]["path"] == "${{ runner.temp }}/guard.txt"
    download = RESULT["steps"][0]
    assert "actions/download-artifact@" in download["uses"]
    assert download["with"] == {"pattern": "guard-mutation-part-*", "path": "reports"}
    assert download["if"] == "needs.pick.outputs.of != '' && needs.pick.outputs.of != '0'"  # nothing to fetch without one
    assert RESULT["steps"][-1]["if"] == "always()"  # the parts are named even when the download failed


PASSED = "guard-mutation: PASS 1 caught\n"


@pytest.mark.parametrize(("pick", "count", "parts", "reports", "named"), [
    ("success", "0", "skipped", [], []),
    ("success", "5", "success", [PASSED, PASSED], []),
    ("success", "5", "failure", [PASSED, "guard-mutation: FAIL 1 survived\n"], ["part 2: guard-mutation: FAIL"]),
    ("success", "5", "cancelled", [None, PASSED], ["part 1: no report"]),
    ("success", "5", "success", [PASSED, "other noise\n"], ["part 2: no PASS line"]),
    ("success", "5", "success", [PASSED, None], ["part 2: no report"]),
    ("success", "5", "failure", [PASSED, PASSED], []),
    ("success", "5", "skipped", [None, None], ["part 1: no report", "part 2: no report"]),
    ("failure", "", "skipped", [], []),
    ("cancelled", "0", "skipped", [], []),
], ids=["no guard", "all parts passed", "a part failed", "a part was cancelled", "a part ended without a PASS line",
        "a part left no report", "a part is red though its report passed", "the parts did not run",
        "the pick failed", "the pick was cancelled"])
def test_the_result_is_green_only_with_a_pass_line_of_every_part(tmp_path, pick, count, parts, reports, named):
    for k, text in enumerate(reports, 1):
        if text is not None:
            folder = tmp_path / "reports" / f"guard-mutation-part-{k}"
            folder.mkdir(parents=True)
            (folder / "guard.txt").write_text(text, encoding="utf-8")
    env = {"PATH": "/usr/bin:/bin", "PICK": pick, "COUNT": count, "OF": str(len(reports)), "PARTS": parts,
           "GITHUB_STEP_SUMMARY": str(tmp_path / "summary")}

    done = subprocess.run(["bash", "-e", "-c", RESULT["steps"][-1]["run"]], cwd=tmp_path, env=env, capture_output=True,
                          text=True, timeout=60)

    green = pick == "success" and (count == "0" or (parts == "success" and not named))
    assert (done.returncode == 0) is green, done.stdout + done.stderr
    summary = (tmp_path / "summary").read_text(encoding="utf-8") if (tmp_path / "summary").exists() else ""
    assert [ln for ln in summary.splitlines() if ln.startswith("part ")] == [
        ln for ln in summary.splitlines() if any(ln.startswith(n) for n in named)] and all(n in summary for n in named)


def step_command(tmp_path, pick, program, body):
    """(the shell text of the step that holds `pick`, run as the runner runs it (`bash -e`), its environment), with
    `program` replaced by a stub of `body`."""
    stub = tmp_path / "bin" / program
    stub.parent.mkdir()
    stub.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    env = {"PATH": f"{stub.parent}{os.pathsep}/usr/bin:/bin", "BASE_REF": "main", "PR_NUMBER": "1",
           "PART": "2", "PARTS": "3", "RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(tmp_path / "output"),
           "GITHUB_STEP_SUMMARY": str(tmp_path / "summary")}
    run = next(s["run"] for job in JOBS.values() for s in job["steps"] if pick in s.get("run", ""))
    return ["bash", "-e", "-c", run], env


def run_step(tmp_path, pick, program, body):
    command, env = step_command(tmp_path, pick, program, body)
    done = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    read = {name: (tmp_path / name).read_text(encoding="utf-8") if (tmp_path / name).exists() else ""
            for name in ("output", "summary")}
    return done, read["output"], read["summary"]


@pytest.mark.parametrize("code", [0, 1, 2, 3, 137])
def test_the_check_step_ends_with_the_tools_own_code_and_reports_its_lines(tmp_path, code):
    done, _, summary = run_step(tmp_path, "--max-seconds", "uv",
                                f'echo "guard-mutation: PASS said {code}: $*"\necho "other noise"\nexit {code}')

    assert done.returncode == code, done.stdout + done.stderr
    assert "part 2 of 3" in summary and "--part 2/3 " in summary
    assert f"guard-mutation: PASS said {code}" in summary and "other noise" not in summary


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


@pytest.mark.parametrize("output", ["", "guard-mutation: said something", "a traceback"])
def test_a_part_that_ends_with_0_without_a_pass_line_is_red(tmp_path, output):
    done, _, _ = run_step(tmp_path, "--max-seconds", "uv", f'echo "{output}"\nexit 0')

    assert done.returncode == 1, done.stdout + done.stderr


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
