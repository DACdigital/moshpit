"""The tests workflow runs each suite in parts, and one job per required check stands for all the parts of its suite.

The workflow file is read as data; the gate's own shell step is run as CI runs it."""

import subprocess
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


def test_each_required_check_name_belongs_to_its_gate_and_to_no_other_job():
    every = [(name, job_id) for job_id in JOBS for name in names_of(job_id)]
    for required, (gate, _) in GATES.items():
        assert [job_id for name, job_id in every if name == required] == [gate]


@pytest.mark.parametrize(("gate", "part"), sorted(set(GATES.values())))
def test_the_gate_always_runs_after_its_parts(gate, part):
    assert JOBS[gate]["if"] == "always()"
    assert JOBS[gate]["needs"] == [part]
    assert JOBS[part]["strategy"]["fail-fast"] is False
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
