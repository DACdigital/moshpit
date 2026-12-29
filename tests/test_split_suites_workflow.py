"""The tests workflow runs a suite in parts, and one job per required check stands for all the parts of its suite.
The merge queue runs the whole suite once, on the runner's git, in six parts. git 2.43 runs on main alone, on a schedule
(or by hand) when main has moved; its required check passes everywhere else with a note, and so does the check for the
latest git, which has no run of its own. A pull request into main runs the selected tests, in one job when they are few
and in three parts otherwise. A pull request into another branch runs no test until its base is main.

The workflow file is read as data; the gate's own shell step is run as CI runs it."""

import fnmatch
import json
import os
import re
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


def expr(text, context):
    """A `${{ }}` expression of this workflow with the given context values. GitHub's && and || return an operand, as
    Python's `and` and `or` do."""
    if not isinstance(text, str) or "${{" not in text:
        return text
    body = re.fullmatch(r"(?:\$\{\{)?(.*?)(?:\}\})?", " ".join(text.split())).group(1)
    words = {"&&": " and ", "||": " or ", "!cancelled()": "True"}
    for ref in sorted(context, key=len, reverse=True):
        words[ref] = repr(context[ref])
    body = re.sub("|".join(map(re.escape, words)), lambda m: words[m.group()], body)
    return eval(body, {"fromJSON": json.loads, "format": lambda f, *a: f.format(*a)})  # noqa: S307  (our own file)


SCHEDULED = ("schedule", "workflow_dispatch")


def context(event, leg, results=None, one_job=None, docs_only="", moved="true"):
    """What the jobs' expressions read. The event "stacked" is a pull request whose base is not main, and "small" one
    into main whose choice of tests fits one job. Off "small" the pick job gave no such answer. `moved` is what the
    main-moved job says on a scheduled or manual run, the only runs that have it."""
    base = {**dict.fromkeys(("push", "merge_group", *SCHEDULED), ""), "stacked": "develop/a-parent"}.get(event, "main")
    one_job = ("true" if event == "small" else "") if one_job is None else one_job
    event = event if event in ("push", "merge_group", *SCHEDULED) else "pull_request"
    results = {"pytest-part": "success", "git-matrix-part": "success", "git-matrix": "success",
               **(results or {})}
    ctx = {"needs.main-moved.outputs.run": moved if event in SCHEDULED else "", "github.event_name": event,
           "github.ref": "refs/heads/main" if event in ("push", *SCHEDULED) else "refs/heads/other", "github.base_ref": base, "matrix.git": leg,
            "needs.pick-tests.outputs.one_job": one_job, "needs.pick-tests.outputs.files": "",
            "needs.pick-tests.outputs.picked": "", "needs.pick-tests.outputs.docs_only": docs_only,
            "needs.queue-run.outputs.green": "",
            "github.event.merge_group.base_sha": "queue-base", "github.event.pull_request.base.ref": base,
            **{f"needs.{job}.result": result for job, result in results.items()}}
    ctx["env.SUITE_HERE"] = str(expr(JOBS["git-matrix"]["env"]["SUITE_HERE"], ctx)).lower()
    return ctx


def suite_jobs(event, **kw):
    """The parts of the git 2.43 suite that run."""
    if not job_runs("git-matrix-part", context(event, None, **kw)):
        return []
    return JOBS["git-matrix-part"]["strategy"]["matrix"]["part"]


def gate_env(gate, event, leg):
    """The env of one gate job: the workflow's, then the job's own."""
    ctx = context(event, leg)
    env = {**WF["env"], **{k: expr(v, ctx) for k, v in JOBS[gate].get("env", {}).items()}}
    return {k: str(v) for k, v in env.items()}


@pytest.mark.parametrize(("event", "moved", "parts"), [
    ("schedule", "true", [1, 2, 3]), ("workflow_dispatch", "true", [1, 2, 3]), ("schedule", "false", []),
    ("schedule", "", []), ("push", "true", []), ("merge_group", "true", []), ("pull_request", "true", []),
    ("stacked", "true", [])])
def test_git_2_43_runs_on_a_scheduled_or_manual_run_of_a_moved_main_only(event, moved, parts):
    assert suite_jobs(event, moved=moved) == parts
    assert gate_env("git-matrix", event, "2.43")["PARTS"] == "3"


def test_a_schedule_that_runs_no_part_skips_the_check_so_that_it_does_not_count_as_a_tested_run():
    assert job_runs("git-matrix", context("schedule", "2.43"))
    assert not job_runs("git-matrix", context("schedule", "2.43", moved="false"))


def test_a_schedule_runs_the_git_jobs_alone_and_never_a_tag_or_a_pytest_check():
    ran = [job_id for job_id in JOBS if job_id not in ("release-tag", "git-oldest-report")
           and job_runs(job_id, context("schedule", "2.43"))]
    assert ran == ["main-moved", "git-matrix-part", "git-matrix"]
    for event in ("push", "merge_group", "pull_request", "stacked"):
        assert not job_runs("main-moved", context(event, None))


@pytest.mark.parametrize(("event", "ref", "moved", "result", "reports"), [
    ("schedule", "refs/heads/main", "true", "failure", True),
    ("workflow_dispatch", "refs/heads/main", "true", "failure", True),
    ("workflow_dispatch", "refs/heads/other", "true", "failure", False),
    ("schedule", "refs/heads/main", "true", "success", False),
    ("schedule", "refs/heads/main", "false", "skipped", False),
    ("merge_group", "refs/heads/main", "true", "failure", False),
    ("push", "refs/heads/main", "true", "failure", False)])
def test_only_a_red_git_run_of_main_is_reported(event, ref, moved, result, reports):
    ctx = {**context(event, None, {"git-matrix": result}, moved=moved), "github.ref": ref}
    assert job_runs("git-oldest-report", ctx) is reports
    assert JOBS["git-oldest-report"]["permissions"] == {"contents": "read", "issues": "write"}
    assert JOBS["main-moved"]["permissions"] == {"contents": "read", "actions": "read"}


def test_the_gate_waits_for_every_job_it_reads():
    assert JOBS["git-matrix"]["needs"] == ["main-moved", "pick-tests", "git-matrix-part", "queue-run"]


def steps_of(job_id, ctx):
    return [s for s in JOBS[job_id]["steps"] if "if" not in s or expr(f"${{{{ {s['if']} }}}}", ctx)]


@pytest.mark.parametrize("event", ["push", "merge_group", "pull_request", "small"])
def test_off_a_schedule_the_git_2_43_check_says_that_the_suite_did_not_run(tmp_path, event):
    runs = steps_of("git-matrix", context(event, "2.43", {"git-matrix-part": "skipped"}))
    assert [s["name"] for s in runs] == ["git 2.43 did not run here"]

    subprocess.run(["bash", "-e", "-c", runs[0]["run"]], check=True, capture_output=True, timeout=30,
                   env={"PATH": "/usr/bin:/bin", "GITHUB_STEP_SUMMARY": str(tmp_path / "s")})

    said = (tmp_path / "s").read_text()
    assert said.startswith("git 2.43: the suite was not run here. It runs on main every 3 hours when main has moved")


@pytest.mark.parametrize(("event", "legs"), [
    ("push", ["2.43", "latest"]), ("merge_group", ["2.43", "latest"]), ("pull_request", ["2.43", "latest"]),
    ("schedule", ["2.43"]), ("workflow_dispatch", ["2.43"])])
def test_a_scheduled_or_manual_run_has_no_latest_leg_that_could_turn_it_red(event, legs):
    assert expr(JOBS["git-matrix"]["strategy"]["matrix"]["git"], context(event, None)) == legs


@pytest.mark.parametrize("event", ["push", "merge_group", "pull_request"])
def test_the_latest_git_check_runs_no_test_and_says_which_git_the_runner_has(event):
    runs = steps_of("git-matrix", context(event, "latest", {"git-matrix-part": "skipped"}))
    assert [s.get("name") for s in runs] == [None, "The latest git has no run of its own"]
    assert runs[0]["uses"].startswith("actions/checkout@")
    assert runs[1]["run"] == "python3 -m tools.git_runs latest" and runs[1]["env"] == {"GH_TOKEN": "${{ github.token }}"}


def test_the_merge_queue_starts_the_tests_workflow_alone_and_is_never_cancelled():
    workflows = {path.name: yaml.safe_load(path.read_text(encoding="utf-8"))
                 for path in (ROOT / ".github" / "workflows").glob("*.yml")}
    # YAML reads a bare `on` as the boolean True. The other workflows are review input and do not run for the queue.
    assert [name for name, wf in workflows.items() if "merge_group" in wf.get("on", wf.get(True))] == ["tests.yml"]
    for event, group in (("merge_group", ""), ("push", ""), ("pull_request", ""), ("schedule", "-git-2.43"),
                         ("workflow_dispatch", "-git-2.43")):
        # each queue entry has its own ref; a git 2.43 run must not take the waiting place of a push to main
        ctx = {**context(event, None), "github.ref": "r"}
        parts = re.findall(r"\$\{\{.*?\}\}", " ".join(WF["concurrency"]["group"].split()))
        assert "tests-" + "".join(expr(part, ctx) for part in parts) == f"tests-r{group}"
    for event, cancels in (("merge_group", False), ("push", False), ("pull_request", True)):
        assert expr(WF["concurrency"]["cancel-in-progress"], context(event, None)) is cancels


def names_of(job_id, event="push"):
    job = JOBS[job_id]
    name = job.get("name", job_id)
    legs = expr(job.get("strategy", {}).get("matrix", {}).get("git"), context(event, None))
    if "${{ github." in " ".join(name.split()):  # evaluated for the event
        return [expr(name, context(event, leg)) for leg in (legs or [None])]
    return [name.replace("${{ matrix.git }}", leg) for leg in legs] if isinstance(legs, list) else [name]


def test_each_required_check_name_belongs_to_its_gate_and_to_no_other_job():
    for event in ("push", "pull_request", "small", "merge_group"):
        every = [(name, job_id) for job_id in JOBS for name in names_of(job_id, event)]
        for required, (gate, _) in GATES.items():
            assert [job_id for name, job_id in every if name == required] == [gate]


@pytest.mark.parametrize(("job_id", "name"), [("pytest-part", "pytest part"), ("git-matrix-part", "git matrix part")])
def test_a_part_job_has_a_name_that_needs_no_evaluation(job_id, name):
    # GitHub does not evaluate the name of a job it skips; it adds the matrix values to a running one itself
    assert JOBS[job_id]["name"] == name


def test_a_stacked_pull_request_has_none_of_the_required_check_names_and_runs_no_test():
    # moved to main, it then waits for a run of its own: a skipped or missing check must not count as passed
    every = [name for job_id in JOBS for name in names_of(job_id, "stacked")]
    assert not set(every) & set(GATES)
    for job_id in JOBS:  # the schema check alone follows a stacked pull request
        assert job_runs(job_id, context("stacked", "2.43")) is (job_id == "schema-versions"), job_id


@pytest.mark.parametrize("workflow", ["tests.yml", "guard-mutation.yml"])
def test_a_text_edit_starts_no_run(workflow):
    # required checks count only from the newest run of a workflow, so a run that tests nothing would hide the real one.
    # The default types are opened, synchronize and reopened; `edited` cannot be limited to a new base.
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8"))
    assert wf[True]["pull_request"] is None  # YAML reads a bare `on` as the boolean True


@pytest.mark.parametrize(("event", "one_job", "parts"), [
    ("push", None, [1, 2, 3, 4, 5, 6]), ("merge_group", None, [1, 2, 3, 4, 5, 6]), ("small", None, [1]),
    ("pull_request", "false", [1, 2, 3]), ("pull_request", "", [1, 2, 3])],
    ids=["main", "the queue", "a few tests", "many tests", "the pick job gave nothing"])
def test_the_number_of_parts_follows_the_choice_and_the_check_expects_the_same(event, one_job, parts):
    ctx = context(event, None, one_job=one_job)
    assert expr(JOBS["pytest-part"]["strategy"]["matrix"]["part"], ctx) == parts
    for job in ("pytest-part", "pytest"):
        assert expr(JOBS[job]["env"]["PARTS"], ctx) == str(len(parts))


def test_a_skipped_or_red_pick_job_does_not_skip_the_tests():
    job = JOBS["pytest-part"]
    assert job["needs"] == ["pick-tests", "queue-run"]
    for said in ("", "false"):  # no answer is not "only docs"
        assert expr(job["if"], context("pull_request", None, docs_only=said))
    assert JOBS["pytest"]["needs"] == ["pick-tests", "pytest-part", "queue-run"]  # it reads the parts number and the summary line


@pytest.mark.parametrize(("event", "picked_files", "ran"), [
    ("small", "sample/test_a.py sample/test_b.py", 7),
    ("pull_request", "sample/test_a.py sample/test_b.py", 7),
    ("pull_request", "", 9)], ids=["a choice in one job", "a choice in parts", "every test in parts"])
def test_the_jobs_of_a_pull_request_run_each_picked_test_once(tmp_path, event, picked_files, ran):
    # the run step of every part as the runner runs it, with a real pytest behind scripts/test.sh, then the check
    (tmp_path / "sample").mkdir()
    for name, count in (("a", 4), ("b", 3), ("c", 2)):
        (tmp_path / "sample" / f"test_{name}.py").write_text(
            "".join(f"def test_{name}{n}():\n    pass\n\n\n" for n in range(count)))
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "test.sh").write_text(f'#!/bin/sh\nexec "{sys.executable}" -m pytest "$@"\n')
    (tmp_path / "scripts" / "test.sh").chmod(0o755)
    ctx = {**context(event, None), "needs.pick-tests.outputs.files": picked_files}
    job = JOBS["pytest-part"]
    step = next(s for s in job["steps"] if "scripts/test.sh" in s.get("run", ""))
    parts = expr(job["strategy"]["matrix"]["part"], ctx)

    for part in parts:
        env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT), "RUNNER_TEMP": str(tmp_path / f"run{part}"),
               "PARTS": expr(job["env"]["PARTS"], ctx), "PART": str(part),
               "FILES": expr(step["env"]["FILES"], ctx)}
        done = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, env=env, capture_output=True, text=True,
                              timeout=60)
        assert done.returncode == 0, done.stdout + done.stderr
        (tmp_path / "reports").mkdir(exist_ok=True)
        (tmp_path / f"run{part}" / "report").rename(tmp_path / "reports" / artifact("pytest-part", None, part))

    done = run_gate_step(tmp_path, "pytest", event, None, "The parts ran every collected test")

    assert done.returncode == 0, done.stdout + done.stderr
    reports = [json.loads(path.read_text()) for path in (tmp_path / "reports").glob("*/part.json")]
    every = [node for report in reports for node in report["ran"]]
    assert len(reports) == len(parts) and len(every) == len(set(every)) == ran


@pytest.mark.parametrize(("gate", "part"), sorted(set(GATES.values())))
def test_the_gate_always_runs_after_its_parts(gate, part):
    assert JOBS[gate]["if"] == "always()" or JOBS[gate]["if"].startswith("always() && ")
    assert part in JOBS[gate]["needs"]
    assert JOBS[part]["strategy"]["fail-fast"] is False
    assert JOBS[part]["timeout-minutes"] == {"pytest-part": 60, "git-matrix-part": 45}[part]
    assert "continue-on-error" not in str(JOBS[part]) + str(JOBS[gate])

# (gate, event, git leg or None, the job whose result and reports the check stands for). The git matrix checks of a pull
# request stand for no job: see the "did not run" test above.
CHECKS = [("pytest", "push", None, "pytest-part"), ("pytest", "merge_group", None, "pytest-part"),
          ("pytest", "pull_request", None, "pytest-part"), ("pytest", "small", None, "pytest-part"),
          *[("git-matrix", event, "2.43", "git-matrix-part") for event in SCHEDULED]]
CASE_IDS = [f"{gate} {leg or ''} on {event}" for gate, event, leg, _ in CHECKS]


@pytest.mark.parametrize(("gate", "event", "leg", "job"), CHECKS, ids=CASE_IDS)
@pytest.mark.parametrize(("result", "green"), [("success", True), ("failure", False), ("skipped", False), ("cancelled", False)])
def test_the_gate_is_green_only_when_the_job_it_stands_for_succeeded(gate, event, leg, job, result, green):
    first = step_of(gate, "Every part succeeded")
    assert "if" not in first or expr(f"${{{{ {first['if']} }}}}", context(event, leg))
    others = {name: "failure" for name in ("pytest-part", "git-matrix-part") if name != job}
    value = expr(first["env"]["RESULT"], context(event, leg, {**others, job: result}))
    done = subprocess.run(["bash", "-e", "-c", first["run"]], env={"RESULT": value, "PATH": "/usr/bin:/bin"},
                          capture_output=True, timeout=30)
    assert (done.returncode == 0) is green


@pytest.mark.parametrize("part", ["pytest-part", "git-matrix-part"])
def test_each_part_runs_its_own_share_and_hands_its_reports_to_the_gate(part):
    steps = JOBS[part]["steps"]
    tests = next(s for s in steps if "scripts/test.sh" in s.get("run", ""))
    assert '--ci-part="$PART/$PARTS"' in tests["run"] and tests["env"]["PART"] == "${{ matrix.part }}"
    upload = steps[-1]
    assert upload["uses"].startswith("actions/upload-artifact@")
    assert upload["with"]["if-no-files-found"] == "error"
    # the report of a red git 2.43 part names the failing tests for the issue; a red pytest part has no reader
    assert upload.get("if") == {"pytest-part": None, "git-matrix-part": "${{ !cancelled() }}"}[part]


ALL_TESTS = [f"tests/test_a.py::test_{n}" for n in range(PARTS * 2)]
LIVE_SKIP = "tests/test_live_smoke.py::test_live_start_gate_done: set MOSHPIT_LIVE=1 to run"


def step_of(job_id, name):
    return next(s for s in JOBS[job_id]["steps"] if s.get("name") == name)


def artifact(part_job, leg, part):
    """The name the part job uploads under."""
    name = JOBS[part_job]["steps"][-1]["with"]["name"]
    return name.replace("${{ matrix.part }}", str(part))


def listed_skip(entry):
    node, _, reason = entry.partition(": ")
    return {"nodeid": node, "reason": reason}


def lay_out(root, job, leg, parts, broken=None):
    """What the download step leaves behind: reports/<artifact name>/ with each part's files."""
    allowed = step_of("git-matrix", "No skipped test outside the allow list")["env"]
    root_only = allowed["ALLOWED_SKIPS"].splitlines()[0]  # the first entry: a test that root cannot run
    for k in range(1, parts + 1):
        folder = root / "reports" / artifact(job, leg, k)
        folder.mkdir(parents=True)
        ran = ALL_TESTS[k - 1::parts]
        skips = [listed_skip(LIVE_SKIP if job == "pytest-part" else root_only)] if k == 1 else []
        if broken == "a test no part ran" and k == parts:
            ran = ran[1:]
        if broken == "a skip outside the allow list in the last part" and k == parts:
            skips = [{"nodeid": "tests/test_a.py::test_new_skip", "reason": "why not"}]
        if broken == "a skip only the root job may have" and k == parts:
            skips = [listed_skip(root_only)]
        if not (broken == "a part report is missing" and k == parts):
            (folder / "part.json").write_text(json.dumps({"part": k, "of": parts, "collected": ALL_TESTS, "ran": ran}))
        if not (broken == "a skip report is missing" and k == parts):
            (folder / "skips.json").write_text(json.dumps({"ran": len(ran), "skips": skips}))


def run_gate_step(root, gate, event, leg, name):
    """The step's shell text as the runner runs it (`bash -e`), in a folder that holds the tools and the reports."""
    step = step_of(gate, name)
    (root / "tools").symlink_to(ROOT / "tools")
    env = {"PATH": f"{Path(sys.executable).parent}{os.pathsep}/usr/bin:/bin", "RUNNER_TEMP": str(root),
           **gate_env(gate, event, leg), **step.get("env", {})}
    return subprocess.run(["bash", "-e", "-c", step["run"]], cwd=root, env=env, capture_output=True, text=True,
                          timeout=60)


BROKEN = {"The parts ran every collected test": ["a test no part ran", "a part report is missing"],
          "No skipped test outside the allow list": ["a skip outside the allow list in the last part",
                                                     "a skip report is missing"]}
ROOT_SKIP = "a skip only the root job may have"  # pytest runs as the runner's user


def gate_steps():
    for case, (gate, event, leg, job) in zip(CASE_IDS, CHECKS, strict=True):
        for name, breaks in BROKEN.items():
            root = [ROOT_SKIP] if gate == "pytest" and name.startswith("No skipped") else []
            for broken in [None, *breaks, *root]:
                yield pytest.param(gate, event, leg, job, name, broken,
                                   id=f"{case} {name}: {broken or 'good reports'}")


@pytest.mark.parametrize(("gate", "event", "leg", "job", "name", "broken"), list(gate_steps()))
def test_the_gate_judges_the_reports_of_every_part(tmp_path, gate, event, leg, job, name, broken):
    parts = int(gate_env(gate, event, leg)["PARTS"])
    lay_out(tmp_path, job, leg, parts, broken)

    done = run_gate_step(tmp_path, gate, event, leg, name)

    assert (done.returncode == 0) is (broken is None), done.stdout + done.stderr


@pytest.mark.parametrize(("gate", "event", "leg", "job"), CHECKS, ids=CASE_IDS)
def test_the_gate_downloads_what_the_parts_upload_and_skips_no_step_it_needs(gate, event, leg, job):
    steps = JOBS[gate]["steps"]
    env = gate_env(gate, event, leg)
    download = next(s for s in steps if s.get("uses", "").startswith("actions/download-artifact@"))
    assert download["with"]["path"] == "reports"
    ran = suite_jobs(event) if gate == "git-matrix" else expr(
        JOBS["pytest-part"]["strategy"]["matrix"]["part"], context(event, None))
    assert int(env["PARTS"]) == len(ran)
    assert all(fnmatch.fnmatchcase(artifact(job, leg, k), download["with"]["pattern"]) for k in ran)
    ran_steps = steps_of(gate, context(event, leg))
    skipped = [s["name"] for s in steps if s not in ran_steps]
    notes = ["git 2.43 did not run here", "The latest git has no run of its own"] if gate == "git-matrix" else []
    assert skipped == [DOCS_NOTE, *notes]


def test_the_pytest_parts_hand_over_their_skips():
    run = next(s["run"] for s in JOBS["pytest-part"]["steps"] if "scripts/test.sh" in s.get("run", ""))
    assert "-p tests.skip_report" in run and '--skip-report="$RUNNER_TEMP/report/skips.json"' in run


@pytest.mark.parametrize(("files", "expected"), [("", []), ("tests/test_a.py tests/test_b.py",
                                                            ["tests/test_a.py", "tests/test_b.py"])],
                         ids=["every test", "the picked ones"])
def test_the_run_step_hands_the_picked_files_to_the_test_script(tmp_path, files, expected):
    run = next(s for s in JOBS["pytest-part"]["steps"] if "scripts/test.sh" in s.get("run", ""))
    assert run["env"]["FILES"] == "${{ needs.pick-tests.outputs.files }}"
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "test.sh").write_text('#!/bin/sh\nprintf "%s\\n" "$@" > args\n')
    (tmp_path / "scripts" / "test.sh").chmod(0o755)

    subprocess.run(["bash", "-e", "-c", run["run"]], cwd=tmp_path, check=True, capture_output=True, timeout=60,
                   env={"PATH": "/usr/bin:/bin", "FILES": files, "PART": "1", "PARTS": "1", "RUNNER_TEMP": str(tmp_path)})

    args = (tmp_path / "args").read_text().splitlines()
    assert args[:args.index("-rfEs")] == expected


@pytest.mark.parametrize(("picked", "said"), [("selected tests only: 3 of 10 test files",) * 2, ("", "all tests")],
                         ids=["a selection", "no choice was made"])
def test_the_required_check_says_which_tests_ran(tmp_path, picked, said):
    assert JOBS["pick-tests"]["outputs"] == {name: f"${{{{ steps.pick.outputs.{name} }}}}"
                                             for name in ("files", "picked", "one_job")} | {
        "docs_only": "${{ steps.docs.outputs.docs_only }}"}
    step = step_of("pytest", "Say which tests this was")
    assert step["env"] == {"PICKED": "${{ needs.pick-tests.outputs.picked }}"}
    assert expr(step["if"], context("pull_request", None))

    subprocess.run(["bash", "-e", "-c", step["run"]], check=True, capture_output=True, timeout=60,
                   env={"PATH": "/usr/bin:/bin", "PICKED": picked, "GITHUB_STEP_SUMMARY": str(tmp_path / "s")})

    assert (tmp_path / "s").read_text() == said + "\n"


def test_tests_are_picked_on_pull_requests_only_and_a_choice_that_does_not_run_leaves_every_test(tmp_path):
    job = JOBS["pick-tests"]
    step = next(s for s in job["steps"] if s.get("id") == "pick")
    for event, picks in (("push", False), ("merge_group", True), ("pull_request", True), ("stacked", False)):
        assert bool(expr(f"${{{{ {job['if']} }}}}", context(event, None))) is picks
    assert job["steps"][0]["with"]["fetch-depth"] == 0
    for event, picks in (("merge_group", False), ("pull_request", True)):  # the queue runs all
        assert bool(expr(f"${{{{ {step['if']} }}}}", context(event, None))) is picks
    assert expr(JOBS["pytest-part"]["steps"][0]["with"]["fetch-depth"], context("pull_request", None)) == "0"
    (tmp_path / "python3").write_text("#!/bin/sh\nexit 3\n")
    (tmp_path / "python3").chmod(0o755)

    subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, check=True, capture_output=True, timeout=60,
                   env={"PATH": f"{tmp_path}:/usr/bin:/bin", "BASE_REF": "x", "GITHUB_STEP_SUMMARY": str(tmp_path / "s")})

    assert (tmp_path / "s").read_text().startswith("all tests: ")


def test_the_merge_queue_compares_schema_versions_with_the_entry_before_it():
    steps = JOBS["pytest-part"]["steps"]
    step = step_of("pytest-part", "Schema versions follow merge order (merge queue)")
    assert step["run"] == "python3 tools/check_schema_versions.py --base 'HEAD^1'"
    for event, depth, runs in (("merge_group", "2", True), ("push", "1", False), ("pull_request", "0", False),
                               ("stacked", "0", False)):
        for part in (1, 2, 3):
            ctx = {**context(event, None), "matrix.part": part}
            assert bool(expr(f"${{{{ {step['if']} }}}}", ctx)) is (runs and part == 1)
        assert expr(steps[0]["with"]["fetch-depth"], context(event, None)) == depth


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


DOCS_NOTE = "Not run: only docs changed"


def job_runs(job_id, ctx):
    """Whether the job's `if` lets it run; `always()` holds in every case here."""
    cond = JOBS[job_id].get("if", "always()").removeprefix("${{").removesuffix("}}")
    return bool(expr(f"${{{{ {cond} }}}}", {**ctx, "always()": True}))


@pytest.mark.parametrize(("event", "base"), [("pull_request", "origin/main"), ("merge_group", "origin/main")])
def test_a_pull_request_and_a_queue_entry_ask_whether_only_docs_changed(tmp_path, event, base):
    assert job_runs("pick-tests", context(event, None))
    step = next(s for s in JOBS["pick-tests"]["steps"] if s.get("id") == "docs")
    assert "if" not in step and expr(step["env"]["BASE"], context(event, None)) == base
    (tmp_path / "python3").write_text('#!/bin/sh\necho "$*" > args\n')
    (tmp_path / "python3").chmod(0o755)

    subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, check=True, capture_output=True, timeout=60,
                   env={"PATH": f"{tmp_path}:/usr/bin:/bin", "BASE": base})

    assert (tmp_path / "args").read_text() == f"-m tools.ci_select --docs-only --base {base}\n"


@pytest.mark.parametrize(("case", "docs_alone"), [
    ("docs on main", True), ("docs behind docs", True), ("docs behind code", False), ("main is not known", False),
    ("main shares no history", False)])
def test_a_queue_entry_leaves_the_tests_out_only_when_nothing_but_docs_is_ahead_of_main(tmp_path, case, docs_alone):
    def git(*args):
        done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=tmp_path,
                              check=True, capture_output=True, text=True, timeout=30)
        return done.stdout.strip()

    def commit(path):
        (tmp_path / path).parent.mkdir(exist_ok=True)
        (tmp_path / path).write_text("x\n")
        git("add", path)
        git("commit", "-qm", path)
        return git("rev-parse", "HEAD")

    git("init", "-q", "-b", "queue")
    on_main = commit("README.md")
    if case == "main shares no history":
        on_main = git("commit-tree", "-m", "other", git("rev-parse", "HEAD^{tree}"))
    if case != "main is not known":
        git("update-ref", "refs/remotes/origin/main", on_main)
    ahead = {"docs behind docs": "docs/a.md", "docs behind code": "src/a.py"}.get(case)
    before = commit(ahead) if ahead else on_main  # what GitHub calls the base of this entry
    commit("docs/b.md")
    (tmp_path / "tools").symlink_to(ROOT / "tools")
    step = next(s for s in JOBS["pick-tests"]["steps"] if s.get("id") == "docs")
    ctx = {**context("merge_group", None), "github.event.merge_group.base_sha": before}

    subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, check=True, capture_output=True, timeout=60,
                   env={"PATH": f"{Path(sys.executable).parent}{os.pathsep}/usr/bin:/bin",
                        "BASE": expr(step["env"]["BASE"], ctx), "GITHUB_OUTPUT": str(tmp_path / "out")})

    assert (tmp_path / "out").read_text() == f"docs_only={str(docs_alone).lower()}\n"


def test_a_push_to_main_never_asks_and_runs_every_test():
    assert not job_runs("pick-tests", context("push", None))
    assert job_runs("pytest-part", context("push", None))


@pytest.mark.parametrize("event", ["pull_request", "small", "merge_group"])
def test_docs_alone_skip_the_test_jobs_and_every_check_still_reports(tmp_path, event):
    ctx = context(event, "2.43", {"pytest-part": "skipped", "git-matrix-part": "skipped"}, docs_only="true")
    assert not job_runs("pytest-part", ctx) and not job_runs("git-matrix-part", ctx)
    for gate in ["pytest", "git-matrix"]:  # the job runs, so its name reports, and the one step left ends well
        assert job_runs(gate, ctx)
        left = steps_of(gate, ctx)  # a step without an `if` would be among them
        assert [s.get("name") for s in left] == [DOCS_NOTE]
        subprocess.run(["bash", "-e", "-c", left[0]["run"]], check=True, capture_output=True, timeout=30,
                       env={"PATH": "/usr/bin:/bin", "GITHUB_STEP_SUMMARY": str(tmp_path / gate)})
        assert "only files under docs/" in (tmp_path / gate).read_text()


@pytest.mark.parametrize(("gate", "event", "leg", "job"), CHECKS, ids=CASE_IDS)
def test_without_a_docs_answer_a_skipped_part_is_red(gate, event, leg, job):
    ctx = context(event, leg, {job: "skipped"})
    first = step_of(gate, "Every part succeeded")
    assert "if" not in first or expr(f"${{{{ {first['if']} }}}}", ctx)
