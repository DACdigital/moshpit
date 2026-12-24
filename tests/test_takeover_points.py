"""Checks, review start, merge request and merge read the task's branch from the project repo. For a task whose folder
has its own git dir they take the branch over first; the sending side runs in the real sandbox."""

import shutil

import pytest

from moshpit import sandbox
from moshpit.flow import takeover
from moshpit.gates.errors import GateError
from moshpit.runs.manager import RunManager
from moshpit.worktree import WorktreeManager
from tests.conftest import run_git
from tests.flow_env import GOOD_ADD, builder
from tests.test_flow import manual  # noqa: F401  (fixture)

pytestmark = pytest.mark.skipif(not sandbox.available()[0], reason="no bubblewrap here")


class Task:
    """A task in review whose folder has its own git dir."""

    def __init__(self, f):
        self.f, self.flow = f, f.c.app.state.flow
        f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
        self.id = f.plan_and_approve_specs()[0]
        f.until(lambda: f.task(self.id)["status"] == "ready", "ready")
        f.ok(f.post(f"/tasks/{self.id}/assign"), 201)
        f.wait_task(self.id, "review")
        with self.flow.conn() as c:
            self.project = self.flow.project(c, "demo")
        folders = WorktreeManager(f.repo, self.project["worktree_dir"], self.project["main_branch"])
        self.folder = folders.path_for(self.id)
        run_git(f.repo, "worktree", "remove", "--force", str(self.folder))
        run_git(f.repo, "branch", "-q", "-D", f"task/{self.id}")
        folders.create_own(self.id)
        self.commit("add.py", GOOD_ADD)

    def commit(self, name: str, text: str, *args: str) -> str:
        (self.folder / name).write_text(text)
        run_git(self.folder, "add", name)
        run_git(self.folder, "-c", "user.name=a", "-c", "user.email=a@localhost", "commit", "-q", "-m", name, *args)
        return run_git(self.folder, "rev-parse", "HEAD")

    def in_project(self) -> str:
        return run_git(self.f.repo, "rev-parse", f"refs/heads/task/{self.id}")

    def checks(self):
        return self.f.ok(self.f.post(f"/tasks/{self.id}/checks/run"))

    def gate(self) -> dict:
        self.checks()
        return self.f.ok(self.f.post(f"/tasks/{self.id}/merge-request"), 201)["approval"]


@pytest.fixture
def t(manual) -> Task:  # noqa: F811
    return Task(manual)


def test_the_checks_run_on_the_commit_of_the_task_folder(t):
    head = t.commit("more.py", "x = 1\n")

    t.checks()

    assert t.in_project() == head
    with t.flow.conn() as c:
        assert c.execute("SELECT commit_sha FROM test_result WHERE task_id = ? ORDER BY rowid DESC", (t.id,)
                         ).fetchone()[0] == head


def test_the_review_starts_on_the_commit_of_the_task_folder(t, monkeypatch):
    # the run start's filter check does not read a folder with its own git dir yet: left out here
    monkeypatch.setattr(RunManager, "_refuse_filters", staticmethod(lambda project, task: None))
    head = t.commit("more.py", "x = 1\n")
    prompts = []

    async def reviewer(client, text, tools):
        prompts.append(text)

    t.f.script.on["reviewer"] = reviewer
    t.f.c.portal.call(t.flow.start_review, "demo", t.id)

    t.f.until(lambda: prompts, "the reviewer started")
    assert t.in_project() == head and f"Commit {head}" in prompts[0]


def test_a_merge_request_does_not_pin_the_older_commit(t):
    t.checks()
    head = t.commit("more.py", "x = 1\n")

    r = t.f.post(f"/tasks/{t.id}/merge-request")

    assert r.status_code == 409 and r.json()["error"]["code"] == "CHECKS_REQUIRED"
    assert t.in_project() == head
    assert t.gate()["payload"]["head"] == head


def test_a_commit_made_after_the_approval_needs_a_new_gate(t):
    gate = t.gate()
    head, main = t.commit("more.py", "x = 1\n"), run_git(t.f.repo, "rev-parse", "main")

    done = t.f.ok(t.f.decide(gate["id"]))

    assert done["effects"]["merge"]["code"] == "BRANCH_MOVED"
    assert t.in_project() == head and run_git(t.f.repo, "rev-parse", "main") == main
    assert [a["payload"]["head"] for a in t.f.approvals("merge")] == [head]


def test_a_rewrite_after_the_approval_stops_the_merge(t):
    gate = t.gate()
    head, main = t.commit("add.py", GOOD_ADD + "\n", "--amend"), run_git(t.f.repo, "rev-parse", "main")

    done = t.f.ok(t.f.decide(gate["id"]))

    merge = done["effects"]["merge"]
    assert merge["code"] == "BRANCH_REWRITTEN" and "ask for the merge again" in merge["message"]
    assert t.in_project() == head and run_git(t.f.repo, "rev-parse", "main") == main
    assert gate["id"] in [a["id"] for a in t.f.approvals("merge", status="withdrawn")]


@pytest.mark.parametrize("step", ["checks", "review", "merge request", "merge"])
def test_a_refused_take_over_stops_the_step(t, step):
    gate = t.gate() if step == "merge" else None
    if step == "merge request":
        t.checks()
    was, main = t.in_project(), run_git(t.f.repo, "rev-parse", "main")
    run_git(t.folder, "update-ref", "-d", f"refs/heads/task/{t.id}")  # the folder has no branch to read
    said = f"task {t.id}: {takeover.MESSAGES['no_task_branch']}"

    if step == "review":
        with pytest.raises(GateError) as e:
            t.f.c.portal.call(t.flow.start_review, "demo", t.id)
        code, message = e.value.code, e.value.message
    elif step == "merge":
        merge = t.f.ok(t.f.decide(gate["id"]))["effects"]["merge"]
        code, message = merge["code"], merge["message"]
    else:
        path = "checks/run" if step == "checks" else "merge-request"
        r = t.f.post(f"/tasks/{t.id}/{path}")
        code, message = r.json()["error"]["code"], r.json()["error"]["message"]

    assert (code, message) == ("TAKEOVER_REFUSED", said)
    assert t.in_project() == was and run_git(t.f.repo, "rev-parse", "main") == main
    assert t.f.task(t.id)["status"] == "review"


def test_a_task_in_a_worktree_is_not_taken_over(manual, monkeypatch):  # noqa: F811
    f = manual
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
    tid = f.plan_and_approve_specs()[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    f.ok(f.post(f"/tasks/{tid}/assign"), 201)
    f.wait_task(tid, "review")
    monkeypatch.setattr(takeover, "take_over", lambda *a, **kw: pytest.fail("taken over"))

    f.ok(f.post(f"/tasks/{tid}/checks/run"))
    f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)


def test_a_folder_is_own_only_when_it_is_no_worktree_and_has_a_base_ref(repo):
    folders = WorktreeManager(repo)
    folders.create("W-1")
    assert not folders.is_own("W-1") and not folders.is_own("T-9")
    run_git(repo, "update-ref", "refs/moshpit/base/W-1", "main")
    assert not folders.is_own("W-1")  # the project's list of worktrees decides first
    folders.create_own("T-1")
    assert folders.is_own("T-1")
    shutil.rmtree(folders.path_for("T-1"))
    assert folders.is_own("T-1")  # a folder that is gone is not a worktree: its take-over refuses


def test_a_review_that_is_refused_for_the_task_state_takes_nothing_over(t):
    was = t.in_project()
    t.commit("more.py", "x = 1\n")
    with t.flow.conn() as c:
        c.execute("UPDATE task SET status = 'building' WHERE id = ?", (t.id,))
        c.commit()

    with pytest.raises(GateError) as e:
        t.f.c.portal.call(t.flow.start_review, "demo", t.id)

    assert e.value.code == "NOT_IN_REVIEW" and t.in_project() == was
