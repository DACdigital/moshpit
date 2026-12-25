"""A task whose folder has its own git dir: its reviewer works in a folder of its own, made from the project at the
commit under review."""

from pathlib import Path

import pytest

from moshpit import sandbox
from tests.conftest import run_git
from tests.test_flow import manual  # noqa: F401  (fixture)
from tests.test_takeover_points import Task

pytestmark = pytest.mark.skipif(not sandbox.available()[0], reason="no bubblewrap here")


@pytest.fixture
def t(manual):  # noqa: F811
    return Task(manual)


def review(t, look=lambda cwd: None):
    """Start a review that approves; returns (its run id, its folder) after `look` saw the folder."""
    seen = []

    async def reviewer(client, text, tools):
        look(Path(client.options.cwd))
        seen.append(Path(client.options.cwd))
        if text.startswith("Review"):
            await tools.review_report("approve", "fine", [])

    t.f.script.on["reviewer"] = reviewer
    run = t.f.c.portal.call(t.flow.start_review, "demo", t.id)["id"]
    t.f.until(lambda: seen and ended(t, run), "the review ran")
    return run, seen[0]


def ended(t, run):
    return [r["status"] for r in t.f.sql("SELECT status FROM run WHERE id = ?", run)] not in ([], ["running"])


def refs(t):
    return run_git(t.f.repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads",
                   f"refs/moshpit/base/{t.id}").splitlines()


def test_the_reviewer_works_in_its_own_folder_at_the_commit_under_review(t):
    head = t.commit("more.py", "x = 1\n")
    (t.folder / "not-committed.py").write_text("y = 2\n")
    seen = {}

    def look(cwd):
        seen.update(head=run_git(cwd, "rev-parse", "HEAD"), names=sorted(p.name for p in cwd.iterdir()),
                    git_is_a_folder=(cwd / ".git").is_dir())

    _, folder = review(t, look)

    assert folder == t.folder.parent / f"{t.id}.review"
    assert seen["head"] == head == t.in_project() and seen["git_is_a_folder"]
    assert "more.py" in seen["names"] and "not-committed.py" not in seen["names"]


def test_the_reviewers_folder_adds_no_branch_and_leaves_the_builders_folder_and_refs(t):
    t.commit("more.py", "x = 1\n")
    (t.folder / "not-committed.py").write_text("y = 2\n")
    t.checks()  # takes the branch over
    before = refs(t)

    review(t)

    assert refs(t) == before and (t.folder / "not-committed.py").exists()


def test_a_resumed_reviewer_keeps_its_folder(t):
    run, folder = review(t)
    (folder / "notes").write_text("kept\n")
    cwds = []

    async def reviewer(client, text, tools):
        cwds.append(Path(client.options.cwd))

    t.f.script.on["reviewer"] = reviewer
    t.f.c.portal.call(lambda: t.flow.get_mgr().resume_run("demo", run, manual=True))
    t.f.until(lambda: cwds, "the reviewer resumed")

    assert cwds == [folder] and (folder / "notes").read_text() == "kept\n"


def test_the_folder_is_made_again_when_the_commit_under_review_changes(t):
    _, folder = review(t)
    (folder / "notes").write_text("of the older commit\n")
    head = t.commit("more.py", "x = 1\n")
    heads = []

    review(t, lambda cwd: heads.append(run_git(cwd, "rev-parse", "HEAD")))

    assert heads == [head] and not (folder / "notes").exists()


def test_a_run_in_the_main_folder_does_not_search_the_reviewers_folder(t):
    _, folder = review(t)
    (folder / ".env").write_text("A=1\n")
    mgr = t.flow.get_mgr()
    specs, start = [], mgr.adapter.start

    async def spy(spec):
        specs.append(spec)
        return await start(spec)

    mgr.adapter.start = spy
    t.f.c.portal.call(mgr.start_lead, "demo")
    t.f.until(lambda: specs, "the lead started")

    assert str(folder / ".env") not in specs[0].deny_read


def test_a_task_in_a_worktree_is_reviewed_in_the_task_folder(manual):  # noqa: F811
    """The control: nothing changes for a task folder that is a worktree."""
    from tests.flow_env import GOOD_ADD, builder

    manual.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
    tid = manual.plan_and_approve_specs()[0]
    manual.until(lambda: manual.task(tid)["status"] == "ready", "ready")
    manual.ok(manual.post(f"/tasks/{tid}/assign"), 201)
    manual.wait_task(tid, "review")
    cwds = []

    async def reviewer(client, text, tools):
        cwds.append(client.options.cwd)

    manual.script.on["reviewer"] = reviewer
    manual.c.portal.call(manual.c.app.state.flow.start_review, "demo", tid)
    manual.until(lambda: cwds, "the reviewer started")

    assert cwds == [manual.task(tid)["worktree_path"]]
