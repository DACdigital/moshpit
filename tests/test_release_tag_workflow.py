"""The tag job in the tests workflow: it runs on a push to main only, after every test job, with the one write permission.

The workflow file is read as data. These tests pin what keeps the write token away from pull requests and forks."""

import re
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
CHECKOUT = re.compile(r"actions/checkout@[0-9a-f]{40}( |$)")
TEST_JOBS = ("pytest-part", "pytest", "git-matrix-part", "git-matrix")
CACHE_JOBS = ("save-caches",)
NOT_ON_PUSH = ("github.event_name == 'pull_request'",
               "github.event_name == 'pull_request' || github.event_name == 'merge_group'")


SCHEDULED_ONLY = {"main-moved", "git-oldest-report"}  # test_split_suites_workflow.py pins when they run


def load(name="tests.yml"):
    data = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    data["triggers"] = data.get("on", data.get(True))  # YAML reads a bare `on` as the boolean True
    return data


@pytest.fixture(scope="module")
def wf():
    return load()


@pytest.fixture(scope="module")
def job(wf):
    assert "release-tag" in wf["jobs"], "the tests workflow has no release-tag job"
    return wf["jobs"]["release-tag"]


def test_no_separate_workflow_reads_the_result_of_another(wf):
    # workflow_run runs with a write token on the result of any workflow, including one started by a fork
    for path in WORKFLOWS.glob("*.yml"):
        triggers = load(path.name)["triggers"]
        assert "workflow_run" not in triggers, path.name
        assert "pull_request_target" not in triggers, path.name
    assert not (WORKFLOWS / "release-tag.yml").exists()


def test_the_job_runs_on_a_push_to_main_only(job):
    cond = " ".join(str(job["if"]).split())
    head = "!cancelled() && github.event_name == 'push' && github.ref == 'refs/heads/main' && (("
    assert cond.startswith(head) and cond.endswith("))")  # the one `||` is inside, so it cannot widen these three
    assert cond.count("||") == 1


def test_the_workflow_triggers_still_include_pull_requests_but_the_job_is_not_one_of_them(wf, job):
    assert "pull_request" in wf["triggers"] and "push" in wf["triggers"]
    assert "pull_request" not in str(job["if"])


def test_the_job_waits_for_every_job_that_runs_on_a_push(wf, job):
    on_push = {n for n, j in wf["jobs"].items()
               if n not in {"release-tag", *SCHEDULED_ONLY} and "github.event_name == 'pull_request' &&" not in " ".join(str(j.get("if", "")).split())
               and str(j.get("if", "")) not in NOT_ON_PUSH}
    needs = job["needs"]
    needs = {needs} if isinstance(needs, str) else set(needs)
    assert on_push and needs == on_push


def tagged(job, results, green="", cancelled=False, event="push", ref="refs/heads/main"):
    """Whether the job's `if` lets it run. GitHub's && binds tighter than ||, as Python's `and` and `or` do."""
    values = {"github.event_name": event, "github.ref": ref, "needs.queue-run.outputs.green": green,
              **{f"needs.{name}.result": results[name] for name in job["needs"]}}
    body = " ".join(job["if"].split()).replace("!cancelled()", str(not cancelled))
    for name in sorted(values, key=len, reverse=True):
        body = body.replace(name, repr(values[name]))
    return eval(body.replace("&&", " and ").replace("||", " or "))  # noqa: S307  (our own file)


def results_of(tests, caches, **other):
    """`tests` is the result of the jobs that test a push; git 2.43 never runs on one."""
    return {"queue-run": "success", **dict.fromkeys(TEST_JOBS, tests), "git-matrix-part": "skipped",
            **dict.fromkeys(CACHE_JOBS, caches), **other}


def test_a_push_that_ran_every_test_green_is_tagged(job):
    assert tagged(job, results_of("success", "skipped"))


def test_a_push_the_queue_already_passed_is_tagged_with_every_test_job_skipped(job):
    assert tagged(job, results_of("skipped", "success"), green="true")


def test_skipped_tests_without_a_green_queue_run_are_not_tagged(job):
    for green in ("", "false"):
        assert not tagged(job, results_of("skipped", "success"), green=green)


@pytest.mark.parametrize(("name", "bad"), [
    (name, bad) for name in TEST_JOBS for bad in ("failure", "cancelled", "skipped")
    if (name, bad) != ("git-matrix-part", "skipped")])
def test_a_test_job_that_did_not_succeed_means_no_tag(job, name, bad):
    assert not tagged(job, results_of("success", "skipped", **{name: bad}))


@pytest.mark.parametrize("bad", ["failure", "cancelled"])
@pytest.mark.parametrize("name", TEST_JOBS + CACHE_JOBS)
def test_a_red_or_cancelled_job_on_an_already_passed_commit_means_no_tag(job, name, bad):
    assert not tagged(job, results_of("skipped", "success", **{name: bad}), green="true")


@pytest.mark.parametrize("name", CACHE_JOBS)
def test_a_cache_job_that_did_not_run_means_no_tag(job, name):
    assert not tagged(job, results_of("skipped", "success", **{name: "skipped"}), green="true")


@pytest.mark.parametrize("change", [{"cancelled": True}, {"event": "merge_group"}, {"event": "pull_request"},
                                    {"ref": "refs/heads/other"}], ids=["cancelled", "queue", "pr", "branch"])
def test_nothing_else_is_tagged(job, change):
    for results, green in ((results_of("success", "skipped"), ""), (results_of("skipped", "success"), "true")):
        assert not tagged(job, results, green=green, **change)


def test_the_workflow_can_only_read_and_only_the_tag_and_the_issue_jobs_can_write(wf, job):
    assert wf["permissions"] == {"contents": "read"}
    assert job["permissions"] == {"contents": "write"}
    for name, other in wf["jobs"].items():
        if name not in ("release-tag", "git-oldest-report"):
            assert "write" not in str(other.get("permissions", "")), name


def test_two_merges_close_together_do_not_race(job):
    assert job["concurrency"] == {"group": "release-tag", "cancel-in-progress": False}


def test_the_job_uses_only_the_pinned_checkout_and_never_pr_code(job):
    uses = [s["uses"] for s in job["steps"] if "uses" in s]
    assert len(uses) == 1 and CHECKOUT.match(uses[0])
    checkout = next(s for s in job["steps"] if "uses" in s)
    assert checkout["with"]["persist-credentials"] is False
    assert checkout["with"]["fetch-depth"] == 0
    assert "ref" not in checkout["with"]


def test_no_event_text_is_pasted_into_a_script(job):
    for step in job["steps"]:
        assert "${{" not in step.get("run", ""), step
    tag = next(s for s in job["steps"] if "run" in s)
    assert tag["run"].strip() == "python3 tools/release_tag.py"
    assert tag["env"]["HEAD_SHA"] == "${{ github.sha }}"
    assert tag["env"]["GH_TOKEN"] == "${{ github.token }}"
