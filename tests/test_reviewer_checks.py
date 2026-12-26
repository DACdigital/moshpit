"""The reviewer of a task with its own git folder runs nothing: it gets the checks' results for exactly the commit
under review, and cannot approve without passing ones."""

from pathlib import Path

import pytest

from moshpit import sandbox
from tests import command_store
from tests.conftest import run_git
from tests.flow_env import GOOD_ADD, builder
from tests.test_flow import manual  # noqa: F401  (fixture)
from tests.test_takeover_points import Task

pytestmark = pytest.mark.skipif(not sandbox.available()[0], reason="no bubblewrap here")

SHOW = "grep -h MARK add.py"  # a test command that prints what the commit says
FAIL = "grep -h MARK add.py no-such-file"  # the same, and it fails
NOT_INSTALLED = "Dependencies are not installed in your folder"


@pytest.fixture
def t(manual):  # noqa: F811
    return Task(manual)


def checked(t, command, marks="# MARK-1\n"):
    """A new commit on the task, and the results of `command` for it."""
    with t.flow.conn() as c:
        command_store.set_command(c, "test", command)
    head = t.commit("add.py", GOOD_ADD + marks)
    t.checks()
    return head


def review(t, verdict=None):
    """Start a review; returns (the reviewer's prompt, what its report said)."""
    prompts, said = [], []

    async def reviewer(client, text, tools):
        if verdict:
            try:
                said.append(await tools.review_report(verdict, "read it", []))
            except ValueError as e:
                said.append(e)
        prompts.append(text)

    t.f.script.on["reviewer"] = reviewer
    t.f.c.portal.call(t.flow.start_review, "demo", t.id)
    t.f.until(lambda: prompts, "the reviewer ran")
    return prompts[0], said[0] if said else None


def reports(t):
    return [r["verdict"] for r in t.f.sql("SELECT verdict FROM review")]


@pytest.mark.parametrize("command, outcome", [(SHOW, "pass"), (FAIL, "fail")])
def test_the_reviewer_is_given_the_results_of_the_commit_under_review(t, command, outcome):
    head = checked(t, command)

    prompt, _ = review(t)

    assert f"Check results for commit {head}" in prompt and NOT_INSTALLED in prompt
    assert f"tests: {outcome}, command `{command}`" in prompt and "# MARK-1" in prompt


def test_only_the_end_of_a_long_output_is_given(t):
    checked(t, SHOW, "".join(f"# MARK-{n:04}\n" for n in range(2000)))

    prompt, _ = review(t)

    assert "# MARK-1999" in prompt and "# MARK-0000" not in prompt


def test_results_of_an_older_commit_are_not_given(t):
    checked(t, SHOW)
    head = t.commit("add.py", GOOD_ADD + "# later\n")

    prompt, _ = review(t)

    assert f"no check results for commit {head}" in prompt and "# MARK-1" not in prompt


def test_an_output_that_cannot_be_read_is_said(t):
    checked(t, SHOW)
    for row in t.f.sql("SELECT log_ref FROM test_result"):
        Path(row["log_ref"]).unlink(missing_ok=True)

    prompt, _ = review(t)

    assert "tests: pass" in prompt and "output not available" in prompt and "# MARK-1" not in prompt


@pytest.mark.parametrize("results", ["none", "failed", "of an older commit"])
def test_no_approval_without_passing_results_for_the_commit(t, results):
    if results != "none":
        checked(t, FAIL if results == "failed" else SHOW)
    if results == "of an older commit":
        t.commit("add.py", GOOD_ADD + "# later\n")

    _, said = review(t, "approve")

    assert isinstance(said, ValueError) and "cannot approve" in str(said) and reports(t) == []


def test_passing_results_for_the_commit_can_be_approved(t):
    checked(t, SHOW)

    _, said = review(t, "approve")

    assert said.startswith("ok") and reports(t) == ["approve"]


def test_changes_can_be_asked_for_without_results(t):
    _, said = review(t, "changes")

    assert said.startswith("ok") and reports(t) == ["changes"]


def test_files_the_checks_leave_reach_neither_the_reviewers_folder_nor_the_commit(t):
    head = checked(t, SHOW)
    review(t, "approve")  # the folder is there, at this commit, before the checks run again
    folder = t.folder.parent / f"{t.id}.review"
    with t.flow.conn() as c:
        command_store.set_command(c, "test", f"touch left-by-checks ../{t.id}.review/left-outside")
    t.checks()
    names = []

    async def reviewer(client, text, tools):
        names.extend(p.name for p in Path(client.options.cwd).iterdir())

    t.f.script.on["reviewer"] = reviewer
    t.f.c.portal.call(t.flow.start_review, "demo", t.id)
    t.f.until(lambda: names, "the reviewer ran again")

    assert "add.py" in names and not {"left-by-checks", "left-outside"} & set(names)
    assert "left" not in run_git(t.f.repo, "ls-tree", "-r", "--name-only", head)
    assert not list(folder.parent.rglob("left-*"))


def test_a_task_in_a_worktree_is_reviewed_as_before(manual):  # noqa: F811
    manual.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
    tid = manual.plan_and_approve_specs()[0]
    manual.until(lambda: manual.task(tid)["status"] == "ready", "ready")
    manual.ok(manual.post(f"/tasks/{tid}/assign"), 201)
    manual.wait_task(tid, "review")
    prompts, said = [], []

    async def reviewer(client, text, tools):
        said.append(await tools.review_report("approve", "fine", []))
        prompts.append(text)

    manual.script.on["reviewer"] = reviewer
    manual.c.portal.call(manual.c.app.state.flow.start_review, "demo", tid)
    manual.until(lambda: prompts, "the reviewer ran")

    assert "Checks: no check results." in prompts[0] and NOT_INSTALLED not in prompts[0]
    assert said[0].startswith("ok")


def test_a_reviewer_that_takes_over_by_handoff_is_given_the_results_too(t):
    head = checked(t, SHOW)
    prompts = []

    async def reviewer(client, text, tools):
        prompts.append(text)

    t.f.script.on["reviewer"] = reviewer
    run = t.f.c.portal.call(t.flow.start_review, "demo", t.id)["id"]
    t.f.until(lambda: prompts, "the reviewer ran")
    t.f.c.portal.call(t.flow.get_mgr().handoff_now, "demo", run, lambda: "read half of it")
    t.f.until(lambda: len(prompts) > 1, "the fresh reviewer ran")

    assert "read half of it" in prompts[-1] and f"Check results for commit {head}" in prompts[-1]


def test_the_given_output_has_no_home_path(t):
    checked(t, SHOW, f"# MARK {Path.home()}/somewhere\n")

    prompt, _ = review(t)

    assert "# MARK ~/somewhere" in prompt and f"{Path.home()}/somewhere" not in prompt
