"""The tests workflow runs each suite in parts, and one job per required check stands for all the parts of its suite.
On a pull request git 2.43 is two parts, and the latest git is the pytest job's run unless that was on another git.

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


def context(event, leg, latest_suite, results=None):
    """What the jobs' expressions read. latest_suite is the output of schema-versions, "" when it did not run. The event
    "stacked" is a pull request whose base is not main."""
    base = {"push": "", "merge_group": "", "pull_request": "main", "stacked": "develop/a-parent"}[event]
    event = "pull_request" if event == "stacked" else event
    results = {"pytest-part": "success", "git-matrix-part": "success", "git-matrix-latest-part": "success",
               **(results or {})}
    return {"github.event_name": event, "github.base_ref": base, "matrix.git": leg, "needs.schema-versions.outputs.latest_suite": latest_suite,
            **{f"needs.{job}.result": result for job, result in results.items()}}


def suite_jobs(event, latest_suite):
    """(job, git, part) of every git matrix suite job that runs."""
    ran = []
    for job_id in ("git-matrix-part", "git-matrix-latest-part"):
        job, ctx = JOBS[job_id], context(event, None, latest_suite)
        if "if" not in job or expr(f"${{{{ {job['if']} }}}}", ctx):  # an `if` is an expression without the braces
            matrix = job["strategy"]["matrix"]
            ran += [(job_id, git, part) for git in expr(matrix["git"], ctx) for part in expr(matrix["part"], ctx)]
    return ran


def gate_env(gate, event, leg, latest_suite):
    """The env of one gate job: the workflow's, then the job's own."""
    ctx = context(event, leg, latest_suite)
    env = {**WF["env"], **{k: expr(v, ctx) for k, v in JOBS[gate].get("env", {}).items()}}
    return {k: str(v).lower() if isinstance(v, bool) else str(v) for k, v in env.items()}


@pytest.mark.parametrize(("event", "latest_suite", "jobs"), [
    ("push", "", [("git-matrix-part", git, k) for git in ("2.43", "latest") for k in (1, 2, 3)]),
    ("pull_request", "false", [("git-matrix-part", "2.43", k) for k in (1, 2)]),
    ("pull_request", "true", [("git-matrix-part", "2.43", k) for k in (1, 2)]
                             + [("git-matrix-latest-part", "latest", k) for k in (1, 2)]),
    ("pull_request", "", [("git-matrix-part", "2.43", k) for k in (1, 2)]
                         + [("git-matrix-latest-part", "latest", k) for k in (1, 2)]),
    ("stacked", "false", []), ("stacked", "true", []),
    ("merge_group", "", [("git-matrix-part", git, k) for git in ("2.43", "latest") for k in (1, 2, 3)]),
], ids=["push", "pr, latest git is the pytest job's", "pr, another latest git", "pr, not known", "stacked",
        "stacked, another latest git", "merge queue"])
def test_the_suite_jobs_that_run(event, latest_suite, jobs):
    assert suite_jobs(event, latest_suite) == jobs


def test_the_gate_waits_for_every_job_it_reads_and_the_latest_git_job_runs_after_a_red_schema_check():
    assert JOBS["git-matrix"]["needs"] == ["git-matrix-part", "git-matrix-latest-part", "pytest-part", "schema-versions"]
    assert " ".join(JOBS["git-matrix-latest-part"]["if"].split()) == (
        "!cancelled() && github.event_name == 'pull_request' && github.base_ref == 'main' "
        "&& needs.schema-versions.outputs.latest_suite != 'false'")


def test_the_latest_git_job_is_the_matrix_job_on_one_leg():
    whole, latest = JOBS["git-matrix-part"], JOBS["git-matrix-latest-part"]
    for key in ("name", "runs-on", "container", "defaults", "timeout-minutes", "steps"):
        assert latest[key] == whole[key], key
    assert latest["needs"] == ["schema-versions"] and latest["env"] == {"PARTS": "2"}
    assert expr(whole["env"]["PARTS"], context("push", None, "")) == "3"
    assert expr(whole["env"]["PARTS"], context("pull_request", None, "false")) == "2"


def test_the_runner_git_is_compared_where_the_pytest_job_runs():
    job = JOBS["schema-versions"]
    assert job["runs-on"] == JOBS["pytest-part"]["runs-on"] and job["if"] == "github.event_name == 'pull_request'"
    step = next(s for s in job["steps"] if s.get("id") == "latest")
    assert step["run"] == "python3 -m tools.git_latest decide" and "if" not in step
    assert job["steps"].index(step) == 1  # before the schema check: its failure must not hide the answer
    assert job["outputs"] == {key: f"${{{{ steps.latest.outputs.{key} }}}}" for key in ("latest_suite", "latest_version")}


def test_the_merge_queue_starts_the_tests_workflow_alone_and_is_never_cancelled():
    workflows = {path.name: yaml.safe_load(path.read_text(encoding="utf-8"))
                 for path in (ROOT / ".github" / "workflows").glob("*.yml")}
    # YAML reads a bare `on` as the boolean True. The other workflows are review input and do not run for the queue.
    assert [name for name, wf in workflows.items() if "merge_group" in wf.get("on", wf.get(True))] == ["tests.yml"]
    assert WF["concurrency"]["group"] == "tests-${{ github.ref }}"  # each queue entry has its own ref
    for event, cancels in (("merge_group", False), ("push", False), ("pull_request", True)):
        assert expr(WF["concurrency"]["cancel-in-progress"], context(event, None, "")) is cancels


def names_of(job_id, event="push"):
    job = JOBS[job_id]
    name = job.get("name", job_id)
    legs = job.get("strategy", {}).get("matrix", {}).get("git")
    if job_id in ("pytest", "git-matrix"):  # the gates: their names are evaluated for the event
        return [expr(name, context(event, leg, "")) if "github." in name else name.replace("${{ matrix.git }}", str(leg))
                for leg in (legs or [None])]
    return [name.replace("${{ matrix.git }}", leg) for leg in legs] if isinstance(legs, list) else [name]


def test_each_required_check_name_belongs_to_its_gate_and_to_no_other_job():
    for event in ("push", "pull_request", "merge_group"):
        every = [(name, job_id) for job_id in JOBS for name in names_of(job_id, event)]
        for required, (gate, _) in GATES.items():
            assert [job_id for name, job_id in every if name == required] == [gate]


def test_a_stacked_pull_request_has_none_of_the_required_check_names_and_no_git_matrix():
    # moved to main, it then waits for a run of its own: a skipped or missing check must not count as passed
    every = [name for job_id in JOBS for name in names_of(job_id, "stacked")]
    assert not set(every) & set(GATES)
    assert not expr(f"${{{{ {JOBS['git-matrix']['if']} }}}}", {**context("stacked", "2.43", ""), "always()": True})
    for event, parts in (("push", [1, 2, 3]), ("merge_group", [1, 2, 3]), ("pull_request", [1, 2, 3]), ("stacked", [1])):
        job = JOBS["pytest-part"]
        assert expr(job["strategy"]["matrix"]["part"], context(event, None, "")) == parts
        assert expr(job["env"]["PARTS"], context(event, None, "")) == str(len(parts))


@pytest.mark.parametrize(("gate", "part"), sorted(set(GATES.values())))
def test_the_gate_always_runs_after_its_parts(gate, part):
    assert JOBS[gate]["if"] == "always()" or JOBS[gate]["if"].startswith("always() && ")
    assert part in JOBS[gate]["needs"]
    assert JOBS[part]["strategy"]["fail-fast"] is False
    assert JOBS[part]["timeout-minutes"] == 45
    assert "continue-on-error" not in str(JOBS[part]) + str(JOBS[gate])

# (gate, event, git leg or None, schema-versions' answer, the job whose result and reports the check stands for)
CHECKS = [("pytest", "push", None, "", "pytest-part"), ("pytest", "pull_request", None, "false", "pytest-part"),
          ("pytest", "stacked", None, "false", "pytest-part"),
          ("git-matrix", "push", "2.43", "", "git-matrix-part"), ("git-matrix", "push", "latest", "", "git-matrix-part"),
          ("git-matrix", "pull_request", "2.43", "false", "git-matrix-part"),
          ("git-matrix", "pull_request", "2.43", "true", "git-matrix-part"),
          ("git-matrix", "pull_request", "latest", "false", "pytest-part"),
          ("git-matrix", "pull_request", "latest", "true", "git-matrix-latest-part"),
          ("git-matrix", "pull_request", "latest", "", "git-matrix-latest-part"),
          ("pytest", "merge_group", None, "", "pytest-part"),
          ("git-matrix", "merge_group", "2.43", "", "git-matrix-part"),
          ("git-matrix", "merge_group", "latest", "", "git-matrix-part")]
CASE_IDS = [f"{gate} {leg or ''} on {event} {answer!r}" for gate, event, leg, answer, _ in CHECKS]


@pytest.mark.parametrize(("gate", "event", "leg", "latest_suite", "job"), CHECKS, ids=CASE_IDS)
@pytest.mark.parametrize(("result", "green"), [("success", True), ("failure", False), ("skipped", False), ("cancelled", False)])
def test_the_gate_is_green_only_when_the_job_it_stands_for_succeeded(gate, event, leg, latest_suite, job, result, green):
    first = JOBS[gate]["steps"][0]
    assert "if" not in first
    others = {name: "failure" for name in ("pytest-part", "git-matrix-part", "git-matrix-latest-part") if name != job}
    value = expr(first["env"]["RESULT"], context(event, leg, latest_suite, {**others, job: result}))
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
    assert upload["with"]["if-no-files-found"] == "error" and "if" not in upload


ALL_TESTS = [f"tests/test_a.py::test_{n}" for n in range(PARTS * 2)]
LIVE_SKIP = "tests/test_live_smoke.py::test_live_start_gate_done: set MOSHPIT_LIVE=1 to run"


def step_of(job_id, name):
    return next(s for s in JOBS[job_id]["steps"] if s.get("name") == name)


def artifact(part_job, leg, part):
    """The name the part job uploads under."""
    name = JOBS[part_job]["steps"][-1]["with"]["name"]
    return name.replace("${{ matrix.git }}", str(leg)).replace("${{ matrix.part }}", str(part))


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
        git = "2.43.0" if broken == "a part ran on another git" and k == parts else "2.56.1"
        if not (broken == "a git version is missing" and k == parts):
            (folder / "git.txt").write_text(f"git version {git}\ngit version {git}\n")


def run_gate_step(root, gate, event, leg, latest_suite, name):
    """The step's shell text as the runner runs it (`bash -e`), in a folder that holds the tools and the reports."""
    step = step_of(gate, name)
    (root / "tools").symlink_to(ROOT / "tools")
    env = {"PATH": f"{Path(sys.executable).parent}{os.pathsep}/usr/bin:/bin", "RUNNER_TEMP": str(root),
           **gate_env(gate, event, leg, latest_suite),
           **{key: value.replace("${{ needs.schema-versions.outputs.latest_version }}", "2.56.1")
              for key, value in step.get("env", {}).items()}}
    return subprocess.run(["bash", "-e", "-c", step["run"]], cwd=root, env=env, capture_output=True, text=True,
                          timeout=60)


BROKEN = {"The parts ran the whole suite": ["a test no part ran", "a part report is missing"],
          "No skipped test outside the allow list": ["a skip outside the allow list in the last part",
                                                     "a skip report is missing"],
          "The pytest parts ran on the latest git": ["a part ran on another git", "a git version is missing"]}


def gate_steps():
    for case, (gate, event, leg, latest_suite, job) in zip(CASE_IDS, CHECKS, strict=True):
        relied = gate == "git-matrix" and job == "pytest-part"
        for name, breaks in BROKEN.items():
            if (gate == "pytest" and name != "The parts ran the whole suite") or (
                    name == "The pytest parts ran on the latest git" and not relied):
                continue
            if relied and name == "No skipped test outside the allow list":
                breaks = [*breaks, "a skip only the root job may have"]
            for broken in [None, *breaks]:
                yield pytest.param(gate, event, leg, latest_suite, job, name, broken,
                                   id=f"{case} {name}: {broken or 'good reports'}")


@pytest.mark.parametrize(("gate", "event", "leg", "latest_suite", "job", "name", "broken"), list(gate_steps()))
def test_the_gate_judges_the_reports_of_every_part(tmp_path, gate, event, leg, latest_suite, job, name, broken):
    parts = int(gate_env(gate, event, leg, latest_suite)["PARTS"])
    lay_out(tmp_path, job, leg, parts, broken)

    done = run_gate_step(tmp_path, gate, event, leg, latest_suite, name)

    assert (done.returncode == 0) is (broken is None), done.stdout + done.stderr


@pytest.mark.parametrize(("gate", "event", "leg", "latest_suite", "job"), CHECKS, ids=CASE_IDS)
def test_the_gate_downloads_what_the_parts_upload_and_skips_no_other_step(gate, event, leg, latest_suite, job):
    steps = JOBS[gate]["steps"]
    env = gate_env(gate, event, leg, latest_suite)
    download = next(s for s in steps if s.get("uses", "").startswith("actions/download-artifact@"))
    pattern = download["with"]["pattern"].replace("${{ env.PREFIX }}", env.get("PREFIX", ""))
    assert download["with"]["path"] == "reports"
    ran = [k for j, git, k in suite_jobs(event, latest_suite) if j == job and git == leg] or expr(
        JOBS["pytest-part"]["strategy"]["matrix"]["part"], context(event, None, latest_suite))
    assert int(env["PARTS"]) == len(ran)
    assert all(fnmatch.fnmatchcase(artifact(job, leg, k), pattern) for k in ran)
    assert [(s["name"], s["if"]) for s in steps if "if" in s] == (
        [("The pytest parts ran on the latest git", "env.RELIED == 'true'")] if gate == "git-matrix" else [])
    assert env.get("RELIED", "false") == str(gate == "git-matrix" and job == "pytest-part").lower()


def test_the_pytest_parts_hand_over_their_git_and_their_skips():
    run = next(s["run"] for s in JOBS["pytest-part"]["steps"] if "scripts/test.sh" in s.get("run", ""))
    assert '{ git --version; /usr/bin/git --version; } > "$RUNNER_TEMP/report/git.txt"' in run
    assert "-p tests.skip_report" in run and '--skip-report="$RUNNER_TEMP/report/skips.json"' in run


@pytest.mark.parametrize(("files", "expected"), [("", []), ("tests/test_a.py tests/test_b.py",
                                                            ["tests/test_a.py", "tests/test_b.py"])],
                         ids=["every test", "the picked ones"])
def test_the_run_step_hands_the_picked_files_to_the_test_script(tmp_path, files, expected):
    run = next(s for s in JOBS["pytest-part"]["steps"] if "scripts/test.sh" in s.get("run", ""))
    assert run["env"]["FILES"] == "${{ steps.pick.outputs.files }}"
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "test.sh").write_text('#!/bin/sh\nprintf "%s\\n" "$@" > args\n')
    (tmp_path / "scripts" / "test.sh").chmod(0o755)

    subprocess.run(["bash", "-e", "-c", run["run"]], cwd=tmp_path, check=True, capture_output=True, timeout=60,
                   env={"PATH": "/usr/bin:/bin", "FILES": files, "PART": "1", "PARTS": "1", "RUNNER_TEMP": str(tmp_path)})

    args = (tmp_path / "args").read_text().splitlines()
    assert args[:args.index("-rs")] == expected


@pytest.mark.parametrize(("picked", "said"), [("selected tests only: 3 of 10 test files",) * 2, ("", "all tests")],
                         ids=["a selection", "no choice was made"])
def test_the_required_check_says_which_tests_ran(tmp_path, picked, said):
    assert JOBS["pytest-part"]["outputs"] == {"picked": "${{ steps.pick.outputs.picked }}"}
    step = step_of("pytest", "Say which tests this was")
    assert step["env"] == {"PICKED": "${{ needs.pytest-part.outputs.picked }}"} and "if" not in step

    subprocess.run(["bash", "-e", "-c", step["run"]], check=True, capture_output=True, timeout=60,
                   env={"PATH": "/usr/bin:/bin", "PICKED": picked, "GITHUB_STEP_SUMMARY": str(tmp_path / "s")})

    assert (tmp_path / "s").read_text() == said + "\n"


def test_tests_are_picked_only_off_main_and_a_choice_that_does_not_run_leaves_every_test(tmp_path):
    step = next(s for s in JOBS["pytest-part"]["steps"] if s.get("id") == "pick")
    for event, picks in (("push", False), ("merge_group", False), ("pull_request", False), ("stacked", True)):
        assert bool(expr(f"${{{{ {step['if']} }}}}", context(event, None, ""))) is picks
    checkout = JOBS["pytest-part"]["steps"][0]["with"]["fetch-depth"]
    assert expr(checkout, context("stacked", None, "")) == "0"
    (tmp_path / "python3").write_text("#!/bin/sh\nexit 3\n")
    (tmp_path / "python3").chmod(0o755)

    subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, check=True, capture_output=True, timeout=60,
                   env={"PATH": f"{tmp_path}:/usr/bin:/bin", "BASE_REF": "x", "GITHUB_STEP_SUMMARY": str(tmp_path / "s")})

    assert (tmp_path / "s").read_text().startswith("all tests: ")


def test_the_merge_queue_compares_schema_versions_with_the_entry_before_it():
    steps = JOBS["pytest-part"]["steps"]
    step = step_of("pytest-part", "Schema versions follow merge order (merge queue)")
    assert step["run"] == "python3 tools/check_schema_versions.py --base 'HEAD^1'"
    for event, depth, runs in (("merge_group", "2", True), ("push", "1", False), ("pull_request", "1", False),
                               ("stacked", "0", False)):
        for part in (1, 2, 3):
            ctx = {**context(event, None, ""), "matrix.part": part}
            assert bool(expr(f"${{{{ {step['if']} }}}}", ctx)) is (runs and part == 1)
        assert expr(steps[0]["with"]["fetch-depth"], context(event, None, "")) == depth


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
