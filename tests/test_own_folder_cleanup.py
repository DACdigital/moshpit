"""A task whose folder has its own git dir: what a person is told when the folder is gone, and what a merge or a cancel
leaves behind."""

import json
import shutil

import pytest

from moshpit import sandbox
from tests.conftest import run_git
from tests.test_flow import manual  # noqa: F401  (fixture)
from tests.test_takeover_points import Task

pytestmark = pytest.mark.skipif(not sandbox.available()[0], reason="no bubblewrap here")


@pytest.fixture
def t(manual) -> Task:  # noqa: F811
    return Task(manual)


def kept(t, kind: str = "replaced") -> str:
    """The names of the project's refs of one kind for this task."""
    return run_git(t.f.repo, "for-each-ref", "--format=%(refname)", f"refs/moshpit/{kind}/{t.id}")


def said_gone(t) -> list[str]:
    """The notes of the audit rows that say the task folder was gone at a step."""
    rows = t.f.sql("SELECT detail FROM audit_event WHERE action = 'task branch taken over' ORDER BY rowid")
    return [d["note"] for d in (json.loads(r["detail"]) for r in rows) if d["outcome"] == "folder gone"]


def rewrite(t) -> None:
    """Take a commit over, then rewrite it in the folder and take that over too: the old tip is kept."""
    t.checks()
    t.commit("add.py", "def add(a, b):\n    return a + b  # again\n", "--amend")
    t.checks()


@pytest.mark.parametrize("step", ["checks/run", "merge-request"])
def test_a_step_on_a_gone_folder_says_that_later_commits_are_lost(t, step):
    t.checks()
    shutil.rmtree(t.folder)

    r = t.f.post(f"/tasks/{t.id}/{step}")

    error = r.json()["error"]
    assert r.status_code == 409 and error["code"] == "TASK_FOLDER_GONE"
    assert f"task {t.id}" in error["message"] and "lost" in error["message"]
    assert "git worktree" not in error["message"]


def test_a_start_on_a_gone_folder_starts_no_run(t):
    shutil.rmtree(t.folder)
    started = []

    async def look(client, text, tools):
        started.append(text)

    t.f.script.on["backend-dev"] = look

    t.f.c.portal.call(t.flow._send_back, "demo", t.id, "fix it")

    cause = t.f.sql("SELECT detail FROM audit_event WHERE action = 'gave up queued start'")
    assert not started and len(cause) == 1 and "TASK_FOLDER_GONE" in cause[0]["detail"]
    t.f.until(lambda: t.f.task(t.id)["status"] == "stuck", "the task is stuck")
    told = " ".join(r["detail"] for r in t.f.sql("SELECT detail FROM audit_event"))
    assert "Then try the step again" in told and "retry the review" not in told


def test_an_approved_commit_is_merged_when_the_folder_is_gone_since(t):
    gate = t.gate()
    head = t.in_project()
    shutil.rmtree(t.folder)

    done = t.f.ok(t.f.decide(gate["id"]))

    assert done["effects"]["merge"]["outcome"] == "merged", done["effects"]["merge"]
    run_git(t.f.repo, "merge-base", "--is-ancestor", head, "main")
    assert len(said_gone(t)) == 1 and "may be lost" in said_gone(t)[0]


def test_a_run_end_on_a_gone_folder_is_recorded_also_with_the_push_off(t):
    shutil.rmtree(t.folder)

    t.f.c.portal.call(t.flow._push_task, "demo", t.id, "A-05.1")

    assert len(said_gone(t)) == 1


def test_a_merge_removes_the_task_folder_and_the_refs_kept_for_it(t):
    rewrite(t)
    assert kept(t) and kept(t, "base")

    done = t.f.ok(t.f.decide(t.gate()["id"]))

    assert done["effects"]["merge"]["outcome"] == "merged", done["effects"]["merge"]
    assert not t.folder.exists() and t.f.task(t.id)["worktree_path"] is None
    assert [kept(t, k) for k in ("base", "kept")] == ["", ""]
    t.f.until(lambda: not kept(t), "the old tips are dropped")
    assert run_git(t.f.repo, "branch", "--list", f"task/{t.id}") == ""


def test_a_cancel_drops_the_old_tips_and_leaves_the_folder(t):
    rewrite(t)
    head = t.in_project()

    t.f.ok(t.f.post(f"/tasks/{t.id}/transition", {"to": "cancelled"}))

    t.f.until(lambda: not kept(t), "the old tips are dropped")
    assert t.folder.is_dir() and kept(t, "base") and t.in_project() == head


def test_a_run_that_ends_after_the_cancel_takes_nothing_over(t):
    t.checks()
    head = t.in_project()
    t.f.ok(t.f.post(f"/tasks/{t.id}/transition", {"to": "cancelled"}))
    t.commit("add.py", "def add(a, b):\n    return b + a\n", "--amend")

    t.f.c.portal.call(t.flow._push_task, "demo", t.id, "A-05.1")

    assert t.in_project() == head and kept(t) == ""


def test_a_drop_that_fails_does_not_stop_the_next_one(t):
    rewrite(t)
    bus = t.f.c.app.state.bus
    gone = {"project_id": "no-such-project", "run_id": None, "kind": "task", "task_id": "T-1", "status": "done"}

    t.f.c.portal.call(bus.publish, gone)
    t.f.ok(t.f.post(f"/tasks/{t.id}/transition", {"to": "cancelled"}))

    t.f.until(lambda: not kept(t), "the old tips are dropped")


def test_a_task_that_is_not_over_keeps_its_old_tips(t):
    rewrite(t)
    run_git(t.f.repo, "update-ref", "refs/moshpit/replaced/T-other/x", t.in_project())

    for tid, status in ((t.id, "review"), ("T-other", "done")):  # the second one shows that the first was read
        event = {"project_id": "demo", "run_id": None, "kind": "task", "task_id": tid, "status": status}
        t.f.c.portal.call(t.f.c.app.state.bus.publish, event)

    t.f.until(lambda: not run_git(t.f.repo, "for-each-ref", "refs/moshpit/replaced/T-other"), "the other tip is dropped")
    assert kept(t)
