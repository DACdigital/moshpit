"""A task whose folder has its own git dir: its reviewer works in a folder of its own, made from the project at the
commit under review."""

import functools
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from moshpit import sandbox
from moshpit.gates.errors import GateError
from moshpit.runs.manager import RunError
from moshpit.worktree import WorktreeError, WorktreeManager
from tests import command_store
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
    assert seen[0] == t.folder.parent / f"{t.id}.review"
    return run, seen[0]


def ended(t, run):
    return [r["status"] for r in t.f.sql("SELECT status FROM run WHERE id = ?", run)] not in ([], ["running"])


def refs(t):
    return run_git(t.f.repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads",
                   f"refs/moshpit/base/{t.id}").splitlines()


def test_the_reviewer_works_in_its_own_folder_at_the_commit_under_review(t):
    head = t.commit("more.py", "x = 1\n")
    (t.folder / "not-committed.py").write_text("y = 2\n")
    t.checks()  # takes the branch over
    before, seen = refs(t), {}

    def look(cwd):
        seen.update(head=run_git(cwd, "rev-parse", "HEAD"), names=sorted(p.name for p in cwd.iterdir()),
                    git_is_a_folder=(cwd / ".git").is_dir())

    review(t, look)

    assert seen["head"] == head == t.in_project() and seen["git_is_a_folder"]
    assert "more.py" in seen["names"] and "not-committed.py" not in seen["names"]
    assert refs(t) == before and (t.folder / "not-committed.py").exists()  # no new branch; the builder's stays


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


@pytest.mark.parametrize("gone", ["removed", "a link in its place"])
def test_a_folder_that_is_not_there_as_a_folder_is_made_again(t, tmp_path, gone):
    _, folder = review(t)
    folder.rename(tmp_path / "was")
    if gone != "removed":
        folder.symlink_to(tmp_path / "was")

    if gone == "removed":
        review(t, lambda cwd: (cwd / ".git").stat())
    else:  # never a run through the link: it is refused
        with pytest.raises(GateError):
            t.f.c.portal.call(t.flow.start_review, "demo", t.id)


@pytest.mark.parametrize("ahead", [False, True])
def test_a_folder_that_a_stop_left_half_made_is_made_again(t, ahead):
    """Also when the task branch is at main's commit, where the first ref of the folder names that commit already."""
    if ahead:
        t.commit("more.py", "x = 1\n")
        t.checks()
    else:
        run_git(t.f.repo, "update-ref", f"refs/heads/task/{t.id}", "main")
        run_git(t.folder, "reset", "-q", "--hard", "main")
    half = t.folder.parent / f"{t.id}.review"
    half.mkdir()
    run_git(t.f.repo, "update-ref", f"refs/moshpit/base/{t.id}.review", "main")

    review(t, lambda cwd: (cwd / ".git").stat())


def test_the_ref_of_the_reviewers_folder_is_there_before_the_folder(t, monkeypatch):
    """A stop between the two then leaves nothing to remove by hand."""
    real, seen, key = os.mkdir, [], f"{t.id}.review"

    def mkdir(path, *args, **kwargs):
        if str(path).endswith(key):
            seen.append(run_git(t.f.repo, "for-each-ref", f"refs/moshpit/base/{key}"))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "mkdir", mkdir)

    review(t)

    assert seen and all(seen)


def test_two_resumes_at_once_make_the_folder_once(t, monkeypatch):
    run, folder = review(t)
    t.commit("more.py", "x = 1\n")
    entered, release, again, calls = threading.Event(), threading.Event(), threading.Event(), []
    real = os.mkdir

    def mkdir(path, *args, **kwargs):  # holds the first start in the middle of making the folder
        if str(path) == str(folder):
            calls.append(True)
            (again if len(calls) > 1 else entered).set()
            assert release.wait(30)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "mkdir", mkdir)

    async def reviewer(client, text, tools):
        pass

    t.f.script.on["reviewer"] = reviewer
    resume = functools.partial(t.flow.get_mgr().resume_run, "demo", run, manual=True)
    first = t.f.c.portal.start_task_soon(resume)
    assert entered.wait(30)
    second = t.f.c.portal.start_task_soon(resume)
    try:
        assert not again.wait(3), "the second resume worked on the folder too"
    finally:
        release.set()
    errors = [e for e in (f.exception(timeout=30) for f in (first, second)) if e]

    assert len(errors) < 2 and all(isinstance(e, RunError) for e in errors), errors
    assert len(calls) == 1 and (folder / "more.py").exists()


def test_no_setup_command_runs_in_the_reviewers_folder(t):
    with t.flow.conn() as c:
        command_store.set_command(c, "setup", "touch of-the-setup")

    review(t)

    assert not list(t.f.repo.rglob("of-the-setup"))


def test_why_the_folder_could_not_be_made_names_no_path(t):
    refs_dir = t.f.repo / ".git" / "refs" / "moshpit" / "base"
    refs_dir.mkdir(parents=True, exist_ok=True)
    (refs_dir / f"{t.id}.review.lock").write_text("")  # git's own words then name a file, with its path

    with pytest.raises(GateError) as e:
        t.f.c.portal.call(t.flow.start_review, "demo", t.id)

    assert e.value.code == "WORKTREE_FAILED" and "update-ref" in e.value.message
    assert str(t.f.repo) not in e.value.message


# the real `start_review` up to past the take-over, started from a run end that queues it while the loop closes
REVIEW_AS_THE_LOOP_CLOSES = """
import asyncio
from functools import partial
from unittest.mock import AsyncMock, MagicMock
from moshpit.flow import service

for name in ("tasks", "takeover", "checks", "branch_sha", "git", "codemap", "hygiene", "task_evidence"):
    setattr(service, name, MagicMock())
service.tasks.get.return_value = {"status": "review", "item_id": None, "title": "t", "owns": [], "description": "", "branch": "task/T-1"}
service.checks.latest.return_value = {}
service.hygiene.outside_owns.return_value = []
m = MagicMock()
m.project.return_value = {"repo_path": ".", "main_branch": "main"}
m._take_over_own_folder = partial(service.FlowService._take_over_own_folder, m)  # the real take-over
m.picture_task = AsyncMock()
m._rejected_unchanged = AsyncMock(return_value=False)

async def main():
    reached = asyncio.Event()

    async def start_run(*args, **kwargs):  # the start is still under way when the loop closes
        print("taken over", m._take_over.called, flush=True)
        reached.set()
        await asyncio.Event().wait()

    m.get_mgr.return_value.start_run = start_run

    async def run_that_ends():
        try:
            await asyncio.sleep(60)
        finally:
            review = asyncio.create_task(service.FlowService.start_review(m, "demo", "T-1"))
            await asyncio.wait([review, asyncio.create_task(reached.wait())], return_when=asyncio.FIRST_COMPLETED)

    task = asyncio.create_task(run_that_ends())
    await asyncio.sleep(0)

asyncio.run(main())
"""


def test_a_review_start_as_the_loop_closes_leaves_no_thread_that_keeps_the_process():
    done = subprocess.run([sys.executable, "-c", REVIEW_AS_THE_LOOP_CLOSES], capture_output=True, text=True, timeout=30)

    assert done.returncode == 0, done.stderr
    assert "taken over True" in done.stdout


def test_a_folder_that_could_not_be_made_takes_no_branch_with_it(t, monkeypatch):
    """Also a task branch at main's commit, which the clean-up of a builder's folder would delete."""
    run_git(t.f.repo, "update-ref", f"refs/heads/task/{t.id}", "main")
    folders = WorktreeManager(t.f.repo, t.project["worktree_dir"], t.project["main_branch"])
    real = os.mkdir

    def full(path, *args, **kwargs):
        if str(path).endswith(f"{t.id}.review"):
            raise OSError(28, "No space left on device")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "mkdir", full)

    with pytest.raises(WorktreeError, match="No space left"):
        folders.review_folder(t.id)

    assert t.in_project() == run_git(t.f.repo, "rev-parse", "main")
