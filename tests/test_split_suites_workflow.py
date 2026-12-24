"""The tests workflow runs each suite in parts, and one job per required check stands for all the parts of its suite.
On a pull request each git version is one part; on a push it is as many as the pytest suite's.

The workflow file is read as data; the gate's own shell step is run as CI runs it."""

import fnmatch
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WF = yaml.safe_load((ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8"))
JOBS = WF["jobs"]
PARTS = int(WF["env"]["PARTS"])
# required check names -> the job that runs the parts of that suite
GATES = {"pytest": ("pytest", "pytest-part"), "git matrix (2.43)": ("git-matrix", "git-matrix-part"),
         "git matrix (latest)": ("git-matrix", "git-matrix-part")}


def names_of(job_id):
    job = JOBS[job_id]
    name = job.get("name", job_id)
    legs = job.get("strategy", {}).get("matrix", {}).get("git")
    return [name.replace("${{ matrix.git }}", leg) for leg in legs] if legs else [name]


# the git matrix jobs take the number of their parts from the event
BY_EVENT = {"part": "${{ fromJSON(github.event_name == 'pull_request' && '[1]' || '[1, 2, 3]') }}",
            "PARTS": "${{ github.event_name == 'pull_request' && '1' || '3' }}"}
GIT_PARTS = {"push": PARTS, "pull_request": 1}


def test_a_pull_request_runs_each_git_as_one_part_and_a_push_as_three():
    assert JOBS["git-matrix-part"]["strategy"]["matrix"]["part"] == BY_EVENT["part"]
    assert JOBS["git-matrix-part"]["env"] == JOBS["git-matrix"]["env"] == {"PARTS": BY_EVENT["PARTS"]}
    assert PARTS == 3 and "env" not in JOBS["pytest-part"]


def test_each_required_check_name_belongs_to_its_gate_and_to_no_other_job():
    every = [(name, job_id) for job_id in JOBS for name in names_of(job_id)]
    for required, (gate, _) in GATES.items():
        assert [job_id for name, job_id in every if name == required] == [gate]


@pytest.mark.parametrize(("gate", "part"), sorted(set(GATES.values())))
def test_the_gate_always_runs_after_its_parts(gate, part):
    assert JOBS[gate]["if"] == "always()"
    assert JOBS[gate]["needs"] == [part]
    assert JOBS[part]["strategy"]["fail-fast"] is False
    if part == "pytest-part":
        assert JOBS[part]["strategy"]["matrix"]["part"] == list(range(1, PARTS + 1))
    assert JOBS[part]["timeout-minutes"] == 45
    assert "continue-on-error" not in str(JOBS[part]) + str(JOBS[gate])


@pytest.mark.parametrize(("gate", "part"), sorted(set(GATES.values())))
@pytest.mark.parametrize(("result", "green"), [("success", True), ("failure", False), ("skipped", False), ("cancelled", False)])
def test_the_gate_is_green_only_when_every_part_succeeded(gate, part, result, green):
    first = JOBS[gate]["steps"][0]
    assert first["env"] == {"RESULT": f"${{{{ needs.{part}.result }}}}"}
    assert "if" not in first
    done = subprocess.run(["bash", "-e", "-c", first["run"]], env={"RESULT": result, "PATH": "/usr/bin:/bin"},
                          capture_output=True, timeout=30)
    assert (done.returncode == 0) is green


@pytest.mark.parametrize("part", ["pytest-part", "git-matrix-part"])
def test_each_part_runs_its_own_share_and_hands_its_reports_to_the_gate(part):
    steps = JOBS[part]["steps"]
    tests = next(s for s in steps if "scripts/test.sh" in s.get("run", ""))
    assert '--ci-part="$PART/$PARTS"' in tests["run"] and tests["env"]["PART"] == "${{ matrix.part }}"
    upload = steps[-1]
    assert upload["uses"].startswith("actions/upload-artifact@")
    assert upload["with"]["if-no-files-found"] == "error" and "if" not in upload


# (gate job, part job, git leg or None): each required check with the reports it has to judge
CHECKS = [("pytest", "pytest-part", None), ("git-matrix", "git-matrix-part", "2.43"),
          ("git-matrix", "git-matrix-part", "latest")]
ALL_TESTS = [f"tests/test_a.py::test_{n}" for n in range(PARTS * 2)]
# (event, its number of parts) for each required check
RUNS = [(gate, part, leg, parts) for gate, part, leg in CHECKS
        for parts in (sorted(set(GIT_PARTS.values())) if leg else [PARTS])]


def step_of(job_id, name):
    return next(s for s in JOBS[job_id]["steps"] if s.get("name") == name)


def artifact(part_job, leg, part):
    """The name the part job uploads under."""
    name = JOBS[part_job]["steps"][-1]["with"]["name"]
    return name.replace("${{ matrix.git }}", str(leg)).replace("${{ matrix.part }}", str(part))


def listed_skip():
    node, _, reason = step_of("git-matrix", "No skipped test outside the allow list")["env"]["ALLOWED_SKIPS"] \
        .splitlines()[0].partition(": ")
    return {"nodeid": node, "reason": reason}


def lay_out(root, part_job, leg, parts, broken=None):
    """What the download step leaves behind: reports/<artifact name>/ with each part's files."""
    for k in range(1, parts + 1):
        folder = root / "reports" / artifact(part_job, leg, k)
        folder.mkdir(parents=True)
        ran = ALL_TESTS[k - 1::parts]
        skips = [listed_skip()] if k == 1 else []
        if broken == "a test no part ran" and k == parts:
            ran = ran[1:]
        if broken == "a skip outside the allow list in the last part" and k == parts:
            skips = [{"nodeid": "tests/test_a.py::test_new_skip", "reason": "why not"}]
        if not (broken == "a part report is missing" and k == parts):
            (folder / "part.json").write_text(json.dumps({"part": k, "of": parts, "collected": ALL_TESTS, "ran": ran}))
        if not (broken == "a skip report is missing" and k == parts):
            (folder / "skips.json").write_text(json.dumps({"ran": len(ran), "skips": skips}))


def run_gate_step(root, gate, leg, parts, name):
    """The step's shell text as the runner runs it (`bash -e`), in a folder that holds the tools and the reports."""
    step = step_of(gate, name)
    (root / "tools").symlink_to(ROOT / "tools")
    env = {"PATH": f"{Path(sys.executable).parent}{os.pathsep}/usr/bin:/bin", "RUNNER_TEMP": str(root),
           "PARTS": str(parts), **{key: value.replace("${{ matrix.git }}", str(leg))
                                   for key, value in step.get("env", {}).items()}}
    return subprocess.run(["bash", "-e", "-c", step["run"]], cwd=root, env=env, capture_output=True, text=True,
                          timeout=60)


GATE_STEPS = [(gate, part, leg, parts, name) for gate, part, leg, parts in RUNS
              for name in ["The parts ran the whole suite",
                           *(["No skipped test outside the allow list"] if leg else [])]]
BROKEN = {"The parts ran the whole suite": ["a test no part ran", "a part report is missing"],
          "No skipped test outside the allow list": ["a skip outside the allow list in the last part",
                                                     "a skip report is missing"]}


@pytest.mark.parametrize(("gate", "part", "leg", "parts", "name", "broken"), [
    pytest.param(gate, part, leg, parts, name, broken,
                 id=f"{gate} {leg or ''} of {parts} {name}: {broken or 'good reports'}")
    for gate, part, leg, parts, name in GATE_STEPS for broken in [None, *BROKEN[name]]])
def test_the_gate_judges_the_reports_of_every_part(tmp_path, gate, part, leg, parts, name, broken):
    lay_out(tmp_path, part, leg, parts, broken)

    done = run_gate_step(tmp_path, gate, leg, parts, name)

    assert (done.returncode == 0) is (broken is None), done.stdout + done.stderr


@pytest.mark.parametrize(("gate", "part", "leg"), CHECKS)
def test_the_gate_downloads_what_the_parts_upload_and_skips_no_step(gate, part, leg):
    steps = JOBS[gate]["steps"]
    download = next(s for s in steps if s.get("uses", "").startswith("actions/download-artifact@"))
    pattern = download["with"]["pattern"].replace("${{ matrix.git }}", str(leg))
    assert download["with"]["path"] == "reports"
    assert all(fnmatch.fnmatchcase(artifact(part, leg, k), pattern) for k in range(1, PARTS + 1))
    assert all("if" not in s for s in steps)


@pytest.mark.parametrize("part", ["pytest-part", "git-matrix-part"])
def test_a_part_may_run_longer_than_the_local_limit_and_ends_before_its_job_does(part):
    tests = next(s for s in JOBS[part]["steps"] if "scripts/test.sh" in s.get("run", ""))
    limit = int(tests["env"]["TEST_SH_TIMEOUT"])
    assert 1800 < limit < JOBS[part]["timeout-minutes"] * 60


@pytest.mark.parametrize("part", ["pytest-part", "git-matrix-part"])
def test_the_reports_outlive_a_late_rerun_of_one_part(part):
    assert JOBS[part]["steps"][-1]["with"]["retention-days"] >= 7


def test_the_pytest_parts_install_the_browser_without_a_package_download():
    run = next(s["run"] for s in JOBS["pytest-part"]["steps"] if "playwright install" in s.get("run", ""))
    assert run.splitlines()[0] == "uv run playwright install chromium"  # the runner image has the system libraries


@pytest.mark.parametrize(("broken", "ok"), [(None, True), ("uv run python", False), ("google-chrome", False)],
                         ids=["both browsers start", "playwright's does not", "the image's chrome does not"])
def test_the_pytest_parts_start_each_browser_once_so_that_none_is_silently_skipped(tmp_path, broken, ok):
    step = next(s for s in JOBS["pytest-part"]["steps"] if "playwright install" in s.get("run", ""))
    for name in ("uv", "google-chrome"):
        (tmp_path / name).write_text(f'#!/bin/sh\necho "{name} $1 $2 PW=$PLAYWRIGHT_BROWSERS_PATH $*" >> log\n'
                                     f'case "{name} $1 $2" in "{broken}"*) exit 1 ;; esac\n', encoding="utf-8")
        (tmp_path / name).chmod(0o755)

    done = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, capture_output=True, text=True, timeout=60,
                          env={"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": "/h", "GITHUB_ENV": str(tmp_path / "env")})

    assert (done.returncode == 0) is ok, done.stdout + done.stderr
    # the tests move HOME, so they find the installed browser only by this name
    assert (tmp_path / "env").read_text(encoding="utf-8") == "PLAYWRIGHT_BROWSERS_PATH=/h/.cache/ms-playwright\n"
    if ok:
        log = (tmp_path / "log").read_text(encoding="utf-8")
        assert any("chromium.launch()" in line and "PW=/h/.cache/ms-playwright" in line for line in log.splitlines())
        assert "google-chrome --headless" in log
        assert "timeout 60 google-chrome " in step["run"]  # a Chrome that hangs must not hold the part


@pytest.mark.parametrize(("failures", "ok"), [(0, True), (1, True), (2, False)],
                         ids=["at once", "on the second try", "never"])
def test_the_sandbox_packages_get_a_time_limit_and_one_more_try(tmp_path, failures, ok):
    run = next(s["run"] for s in JOBS["pytest-part"]["steps"] if "bubblewrap socat passt" in s.get("run", ""))
    lines = run.splitlines()
    first = lines[:next(i for i, line in enumerate(lines) if "packaging/apparmor" in line)]
    (tmp_path / "sudo").write_text(f'#!/bin/sh\necho "$*" >> log\n'
                                   f'[ "$(grep -c "apt-get update" log)" -gt {failures} ]\n', encoding="utf-8")
    (tmp_path / "sudo").chmod(0o755)

    done = subprocess.run(["bash", "-e", "-c", "\n".join(first)], cwd=tmp_path, capture_output=True, text=True,
                          timeout=60, env={"PATH": f"{tmp_path}:/usr/bin:/bin"})

    calls = (tmp_path / "log").read_text(encoding="utf-8").splitlines()
    assert (done.returncode == 0) is ok, done.stdout + done.stderr
    assert all(call.startswith("timeout ") for call in calls)
    assert calls[0] == "timeout 180 apt-get update"  # a package list download has taken 82 s on a runner
    assert len([c for c in calls if "apt-get update" in c]) == min(failures, 1) + 1
