"""Checks, review start, merge request and merge read the task's branch from the project repo. For a task whose folder
has its own git dir they take the branch over first; the sending side runs in the real sandbox."""

import asyncio
import functools
import json
import shutil

import pytest

from moshpit import sandbox
from moshpit.flow import acceptance, takeover
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from moshpit.runs.manager import RunManager
from moshpit.worktree import WorktreeManager
from tests.conftest import run_git
from tests.flow_env import GOOD_ADD, builder
from tests.test_control_mcp import Mcp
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


def card(t, gate_id: str) -> dict:
    return next(a for status in ("approved", "withdrawn") for a in t.f.approvals("merge", status=status)
                if a["id"] == gate_id)


def test_a_merge_refused_after_a_take_over_keeps_its_reason_and_retry_on_the_card(t):
    gate = t.gate()
    t.commit("more.py", "x = 1\n")
    (t.f.repo / ".moshpit" / "roadmap.yaml").write_text("changed, not committed\n")

    done = t.f.ok(t.f.decide(gate["id"]))

    assert done["effects"]["merge"]["code"] == "REPO_DIRTY"
    shown = card(t, gate["id"])
    assert "uncommitted" in shown["decision_warning"] and shown["merge_retry"]


def test_a_rewrite_after_the_approval_stops_the_merge(t):
    gate = t.gate()
    head, main = t.commit("add.py", GOOD_ADD + "\n", "--amend"), run_git(t.f.repo, "rev-parse", "main")

    done = t.f.ok(t.f.decide(gate["id"]))

    merge = done["effects"]["merge"]
    assert merge["code"] == "BRANCH_REWRITTEN" and "ask for the merge again" in merge["message"]
    assert t.in_project() == head and run_git(t.f.repo, "rev-parse", "main") == main
    shown = card(t, gate["id"])
    assert shown["status"] == "withdrawn" and "was rewritten" in shown["decision_warning"] and not shown["merge_retry"]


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
    with t.flow.conn() as c:
        row = c.execute("SELECT actor_type, detail FROM audit_event WHERE action = 'task branch taken over'"
                        " AND object_id = ? ORDER BY id DESC", (t.id,)).fetchone()
    assert row["actor_type"] == "moshpit"
    assert json.loads(row["detail"]) == {"outcome": "refused", "category": "no_task_branch"}
    if step == "merge":
        shown = card(t, gate["id"])
        assert takeover.MESSAGES["no_task_branch"] in shown["decision_warning"] and shown["merge_retry"]


@pytest.mark.parametrize("who", ["review start", "the lead", "an MCP client"])
def test_a_take_over_does_not_run_on_the_event_loop(t, monkeypatch, who):
    gate = None if who == "review start" else t.gate()
    real, ran_on, later = takeover.take_over, [], []

    async def note() -> None:
        later.append(True)

    def spy(*args, **kwargs):
        try:
            asyncio.get_running_loop()
            ran_on.append("the event loop")
        except RuntimeError:
            ran_on.append("a thread")
        t.flow._later(note)  # work a step starts from there must reach the loop
        return real(*args, **kwargs)

    monkeypatch.setattr(takeover, "take_over", spy)
    if who == "review start":
        monkeypatch.setattr(RunManager, "_refuse_filters", staticmethod(lambda project, task: None))
        t.f.c.portal.call(t.flow.start_review, "demo", t.id)
    elif who == "the lead":
        with t.flow.conn() as c:
            c.execute("UPDATE approval SET mode = 'lead' WHERE project_id = 'demo' AND id = ?", (gate["id"],))
            c.commit()
        lead = t.f.sql("SELECT id FROM agent WHERE role_id = 'lead'")[0]["id"]
        decide = functools.partial(t.f.c.app.state.gate_client.decide, project_id="demo")
        done = t.f.c.portal.call(decide, gate["id"], "approve", "tests pass", lead)
        assert done["effects"]["merge"]["outcome"] == "merged"
    else:
        t.f.ok(t.f.c.put(t.f.p + "/mcp-can-decide", json={"mcp_can_decide": True}))
        done = Mcp(t.f).ok("decide", project_id="demo", approval_id=gate["id"], outcome="approve", reason="tests pass")
        assert done["effects"]["merge"]["outcome"] == "merged"

    assert ran_on == ["a thread"]
    t.f.until(lambda: later, "the work started from the thread ran")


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
    folders.path_for("T-1").symlink_to(folders.path_for("W-1"))
    assert folders.is_own("T-1")  # a link to a worktree is not that worktree
    folders.path_for("T-9").symlink_to(folders.path_for("W-1"))
    assert not folders.is_own("T-9")


def test_a_review_that_is_refused_for_the_task_state_takes_nothing_over(t):
    was = t.in_project()
    t.commit("more.py", "x = 1\n")
    with t.flow.conn() as c:
        c.execute("UPDATE task SET status = 'building' WHERE id = ?", (t.id,))
        c.commit()

    with pytest.raises(GateError) as e:
        t.f.c.portal.call(t.flow.start_review, "demo", t.id)

    assert e.value.code == "NOT_IN_REVIEW" and t.in_project() == was


@pytest.mark.parametrize("step", ["the automatic merge request", "a write of scenarios"])
def test_work_started_by_a_step_in_a_thread_reaches_the_loop(manual, monkeypatch, step):  # noqa: F811
    f = manual
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
    tid = f.plan_and_approve_specs()[0]
    f.until(lambda: f.task(tid)["status"] == "ready", "ready")
    flow, later = f.c.app.state.flow, []

    async def note():
        later.append(True)

    # as the effects of a gate that a rule approves at once do, inside the step
    def approved_at_once(*args, **kwargs):
        flow._later(note)
        return {}

    if step == "the automatic merge request":
        monkeypatch.setattr(flow, "request_merge", approved_at_once)
        f.c.portal.call(flow._auto_merge_request, "demo", tid)
    else:
        monkeypatch.setattr(acceptance, "write_scenarios", lambda *a, **kw: {"no_criteria": True})
        monkeypatch.setattr(approvals, "raise_gate", lambda *a, **kw: None)
        monkeypatch.setattr(flow, "_gate_out", approved_at_once)
        f.c.portal.call(flow.scenarios_write, "demo", "agent", "US-1", [], None)

    f.until(lambda: later, "the work started from the thread ran")


def test_an_mcp_decision_for_a_project_that_is_not_there_says_so(manual):  # noqa: F811
    failed, said = Mcp(manual).call("decide", project_id="nope", approval_id="A-1", outcome="approve", reason="r")

    assert failed and "project 'nope' not found" in str(said)
