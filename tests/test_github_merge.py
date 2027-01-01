"""The merge step of a task that merges by its pull request: the merge and what stops it before the claim. The
repository on the server is a real bare one; `gh` is fake and merges in it. No network."""

import json
import subprocess

import pytest

from moshpit.flow import github_main, github_merge
from moshpit.gates.errors import GateError
from tests.test_flow import build_flow  # noqa: F401  (build_flow is a fixture)
from tests.test_merge_on_github import approved_at_the_gate
from tests.test_pr_ready import app  # noqa: F401  (app is a fixture)
from tests.test_push_caller import forge, needs_sandbox  # noqa: F401  (forge is a fixture)
from tests.test_push_task import run_git

pytestmark = needs_sandbox


def said(state="completed", conclusion="success"):
    return {"id": 1, "name": "test", "status": state, "conclusion": conclusion}


class Server:
    """GitHub's API for one pull request, over the bare repository."""

    def __init__(self, app, tid):  # noqa: F811
        self.app, self.tid, self.calls = app, tid, []
        self.sha = app.head(tid)
        self.runs, self.reviews = [said()], [{"id": 99, "commit_id": self.sha, "state": "COMMENTED", "body": ""}]
        self.pull = {"state": "open", "draft": False, "merged": False, "merge_commit_sha": None, "head": {"sha": self.sha},
                     "base": {"ref": "main"}}
        self.fail: dict[str, str] = {}  # the end of an endpoint -> stderr
        self.merge_answer = None  # stderr of the merge call; with `merges_anyway` GitHub did it all the same
        self.merges_anyway = False
        self.before: dict = {}  # the end of an endpoint -> a call made before the answer

    def main(self):
        return run_git(self.app.server, "rev-parse", "refs/heads/main")

    def merge(self):
        tree = run_git(self.app.server, "merge-tree", "--write-tree", self.main(), self.sha)
        commit = run_git(self.app.server, "-c", "user.name=g", "-c", "user.email=g@localhost", "commit-tree", tree,
                         "-p", self.main(), "-p", self.sha, "-m", "Merge pull request #1")
        run_git(self.app.server, "update-ref", "refs/heads/main", commit)
        self.pull |= {"state": "closed", "merged": True, "merge_commit_sha": commit}
        return commit

    def merge_calls(self):
        return [body for end, body in self.calls if end == "merge"]

    def __call__(self, argv, stdin=None, cwd=None, env=None):
        assert argv[:2] == ["gh", "api"], argv
        path = argv[2].split("?")[0]
        end = path.rsplit("/", 1)[-1]
        end = "pull" if end.isdigit() else "branch" if "/git/ref/" in path else end
        self.calls.append((end, json.loads(stdin) if stdin else None))
        if end in self.before:
            self.before.pop(end)()

        def answer(out):
            return subprocess.CompletedProcess(argv, 0, json.dumps(out), "")

        def error(words):
            return subprocess.CompletedProcess(argv, 1, "", words)

        if end in self.fail:
            return error(self.fail[end])
        if end == "merge":
            if self.merge_answer:
                if self.merges_anyway:
                    self.merge()
                return error(self.merge_answer)
            return answer({"merged": True, "sha": self.merge()})
        pages = {"status": "statuses", "check-runs": "check_runs", "check-suites": "check_suites"}
        if end in pages:
            items = self.runs if end == "check-runs" else []
            return answer([{"total_count": len(items), pages[end]: items}])
        return answer({"pull": self.pull, "reviews": [self.reviews],
                       "branch": {"ref": "refs/heads/main", "object": {"sha": self.main()}}}[end])


@pytest.fixture
def m(app):  # noqa: F811
    """A task built to merge on GitHub, its merge gate approved, moshpit's review posted."""
    tid, gate_id = approved_at_the_gate(app, on=True)
    app.f.ok(app.f.decide(gate_id))  # the local merge is refused: the task stays in review
    app.idle()
    server = Server(app, tid)
    now = [1000.0]
    memory = github_merge.Memory(clock=lambda: now[0])
    with app.flow.conn() as c:
        c.execute("INSERT INTO review_post (project_id, review_uid, task_id, pr, github_review_id, created_at)"
                  " SELECT r.project_id, r.uid, r.task_id, t.pr_number, 99, r.created_at FROM review r JOIN task t"
                  " ON t.project_id = r.project_id AND t.id = r.task_id WHERE r.task_id = ?", (tid,))
        c.commit()

    def step(later=0, runner=server, stopping=None):
        now[0] += later
        with app.flow.conn() as c:
            project = app.flow.project(c, "demo")
            # as the flow calls it: a main that moved since the merge check is checked again, then the step runs again
            return app.flow._merge_on_checked_main(c, "demo", tid, lambda: {"step": github_merge.step(
                c, project, tid, bus=app.flow.bus, memory=memory, runner=runner, actor_type="human", actor_id="owner",
                auto_review=True, stopping=stopping,
                take_main=lambda: github_main.take(c, project, bus=app.flow.bus))})["step"]

    server.step = step
    server.merge_now = lambda: (step(), step(later=120))[1]  # the first look starts the quiet time
    server.row = lambda: app.f.sql("SELECT status, forge_state FROM task WHERE id = ?", tid)[0]
    server.log = lambda: [json.loads(r["detail"])["outcome"] for r in app.f.sql(
        "SELECT detail FROM audit_event WHERE action = 'github merge' ORDER BY id")]
    return server


def done(m):
    assert dict(m.row()) == {"status": "done", "forge_state": "merged"}
    repo = m.app.f.repo
    run_git(repo, "merge-base", "--is-ancestor", m.pull["merge_commit_sha"], "main")
    assert not run_git(repo, "branch", "--list", f"task/{m.tid}")
    assert m.app.f.sql("SELECT 1 FROM audit_event WHERE action LIKE 'remote branch%'")  # its delete was asked for


def test_the_task_is_merged_on_github_and_is_done_once_main_is_back(m):
    assert m.step() == github_merge.Step("wait", "settling") and not m.merge_calls()
    assert m.step(later=119).why == "settling"
    assert m.step(later=1) == github_merge.Step("done", "merged")
    assert m.merge_calls() == [{"sha": m.sha, "merge_method": "merge"}] and m.log() == ["claimed", "merged"]
    done(m)


def review(**over):
    return lambda m: m.reviews[0].update(over)


def pull(**over):
    return lambda m: m.pull.update(over)


def someone_pushes_to_main(m):
    def push():
        tree = run_git(m.app.server, "rev-parse", "main^{tree}")
        commit = run_git(m.app.server, "-c", "user.name=p", "-c", "user.email=p@localhost", "commit-tree", tree,
                         "-p", m.main(), "-m", "a person's commit")
        run_git(m.app.server, "update-ref", "refs/heads/main", commit)

    m.before["branch"] = push


NOT_NOW = {
    "no review on GitHub": (lambda m: m.reviews.clear(), "wait", "review"),
    "another review": (review(id=7), "wait", "review"),
    "a review of another commit": (review(commit_id="b" * 40), "wait", "review"),
    "a dismissed review": (review(state="DISMISSED"), "wait", "review"),
    "a failed check": (lambda m: m.runs.append(said(conclusion="failure") | {"id": 2, "name": "lint"}), "stop", "failed"),
    "a running check": (lambda m: m.runs.append(said("queued", None) | {"id": 2}), "wait", "running"),
    "no check at all": (lambda m: m.runs.clear(), "wait", "empty"),
    "checks nobody can read": (lambda m: m.fail.update(status="gh: no (HTTP 403)"), "wait", "unreadable"),
    "main moved on GitHub": (someone_pushes_to_main, "wait", "main"),
    "a draft": (pull(draft=True), "wait", "draft"),
    "closed": (pull(state="closed"), "stop", "closed"),
    "another base": (pull(base={"ref": "release"}), "stop", "base"),
    "another head": (pull(head={"sha": "b" * 40}), "stop", "head_moved"),
    "GitHub does not answer": (lambda m: m.fail.update(pull="gh: no (HTTP 502)"), "wait", "github"),
}


@pytest.mark.parametrize(("change", "outcome", "why"), NOT_NOW.values(), ids=NOT_NOW)
def test_nothing_is_claimed_or_merged(m, change, outcome, why):
    m.step()
    change(m)
    got = m.step(later=120)
    if why in ("running", "empty", "failed"):
        assert got.outcome == outcome and got.why == why
    else:
        assert (got.outcome, got.why) == (outcome, why)
    assert not m.merge_calls() and m.log() == [] and dict(m.row()) == {"status": "review", "forge_state": "pr_ready"}


def sql(m, statement):
    with m.app.flow.conn() as c:
        c.execute(statement)
        c.commit()


def test_a_forge_section_that_nobody_approved_makes_no_call(m):
    from tests.test_open_pr import FORGE, configure

    configure(m.app.data, "demo", m.app.key, forge={**FORGE, "approved": None})
    assert m.step() == github_merge.Step("wait", "off") and m.calls == []


@pytest.mark.parametrize(("statement", "outcome", "why"), [
    ("UPDATE task SET status = 'building'", "stop", "not_in_review"),
    ("UPDATE task SET pr_number = NULL", "wait", "no_pull_request")], ids=["at its builder", "no pull request"])
def test_a_task_that_has_nothing_to_merge_makes_no_call(m, statement, outcome, why):
    sql(m, statement)
    assert m.step() == github_merge.Step(outcome, why) and m.calls == []


@pytest.mark.parametrize("took", [None, {"outcome": "refused"}, {"outcome": "failed"}], ids=["off", "refused", "failed"])
def test_without_githubs_main_nothing_is_merged(m, took):
    with m.app.flow.conn() as c:
        got = github_merge.step(c, m.app.flow.project(c, "demo"), m.tid, bus=m.app.flow.bus, memory=github_merge.Memory(),
                                runner=m, actor_type="human", actor_id="owner", auto_review=True, take_main=lambda: took)
    assert got == github_merge.Step("wait", "main") and [end for end, _ in m.calls] == ["pull"]


def test_a_posted_review_that_asked_for_changes_does_not_count(m):
    sql(m, "INSERT INTO review (project_id, uid, task_id, verdict, created_at) SELECT project_id, 'old', task_id,"
           " 'changes', '2000-01-01' FROM review_post")
    sql(m, "UPDATE review SET rowid = -1 WHERE uid = 'old'")  # older than the approving one
    sql(m, "INSERT INTO review_post (project_id, review_uid, task_id, pr, github_review_id, created_at)"
           " SELECT project_id, 'old', task_id, pr, 5, created_at FROM review_post LIMIT 1")
    m.reviews[0]["id"] = 5
    assert m.step() == github_merge.Step("wait", "review")


@pytest.mark.parametrize("change", ["status = 'building'", "forge_state = 'pr_open'"], ids=["rework", "draft again"])
def test_a_task_that_changes_during_the_reads_is_not_claimed(m, change):
    m.step()
    m.before["branch"] = lambda: sql(m, f"UPDATE task SET {change}")
    assert m.step(later=120) == github_merge.Step("wait", "changed") and m.log() == [] and not m.merge_calls()


def test_newer_work_on_the_branch_keeps_its_folder(m):
    folder = m.app.f.sql("SELECT worktree_path FROM task WHERE id = ?", m.tid)[0]["worktree_path"]

    def more_work():
        run_git(folder, "commit", "-q", "--allow-empty", "-m", "newer")

    m.before["merge"] = more_work
    assert m.merge_now() == github_merge.Step("stop", "newer_work")
    assert run_git(folder, "log", "-1", "--format=%s") == "newer" and m.row()["status"] == "review"


def test_a_pull_request_that_a_person_merged_is_taken_over(m):
    m.step()
    m.merge()
    assert m.step(later=120) == github_merge.Step("done", "merged") and not m.merge_calls()
    done(m)


def main_moves(m):
    """GitHub's main has a commit that the merge check of the card did not see."""
    repo = m.app.f.repo
    (repo / "notes.txt").write_text("a note\n")
    run_git(repo, "add", "notes.txt")
    run_git(repo, "commit", "-q", "-m", "main moves")
    run_git(repo, "push", "-q", "-f", str(m.app.server), "main:main")


@pytest.mark.parametrize(("moves", "runs"), [(False, []), (True, [1])], ids=["main as checked", "main moved"])
def test_the_merge_check_runs_once_for_a_main_that_moved(m, monkeypatch, moves, runs):
    from moshpit.flow import checks

    ran, real = [], checks.merged_with_main
    monkeypatch.setattr(checks, "merged_with_main", lambda *a, **k: (ran.append(1), real(*a, **k))[1])
    if moves:
        main_moves(m)
    m.step()
    m.step(later=1)
    assert ran == runs
    assert m.step(later=120) == github_merge.Step("done", "merged")


def test_a_failed_merge_check_on_a_main_that_moved_withdraws_the_card(m, monkeypatch):
    from moshpit.flow import checks

    main_moves(m)
    monkeypatch.setattr(checks, "merged_with_main", lambda *a, **k: {"ok": False, "reason": "tests_fail"})
    with pytest.raises(GateError) as e:
        m.step()
    assert e.value.code == "MERGE_CHECK" and "main has moved" in e.value.message
    assert [end for end, _ in m.calls] == ["pull"] and not m.merge_calls()
    assert [r["status"] for r in m.app.f.sql("SELECT status FROM approval WHERE gate = 'merge' ORDER BY rowid DESC LIMIT 1")] == ["withdrawn"]


def test_the_quiet_time_is_counted_from_the_last_change():
    now = [5.0]
    memory = github_merge.Memory(clock=lambda: now[0])
    assert memory.unchanged_for("T-1", ("a",)) == 0
    now[0] += 9
    assert memory.unchanged_for("T-1", ("a",)) == 9 and memory.unchanged_for("T-2", ("a",)) == 0
    assert memory.unchanged_for("T-1", ("b",)) == 0
    memory.forget("T-1")
    now[0] += 3
    assert memory.unchanged_for("T-1", ("b",)) == 0


def test_a_wanted_scenario_change_is_not_merged_on_github(m):
    # GitHub merges the branch as it is: the new tests of the change would not reach main
    sql(m, "UPDATE approval SET payload = json_set(payload, '$.scenario_changes', json('[{\"id\": \"SC-1\"}]'))"
           " WHERE gate = 'merge'")
    with pytest.raises(GateError) as e:
        m.step()
    assert e.value.code == "CHANGE_NOT_ON_GITHUB" and not m.merge_calls()
