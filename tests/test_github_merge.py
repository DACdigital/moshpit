"""The merge step of a task that merges by its pull request: rules, claim, merge call, lost answer, the way back. The
repository on the server is a real bare one; `gh` is fake and merges in it. No network."""

import json
import subprocess

import pytest

from moshpit import stops
from moshpit.flow import github_main, github_merge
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
            return github_merge.step(
                c, project, tid, bus=app.flow.bus, memory=memory, runner=runner, actor_type="human", actor_id="owner",
                auto_review=True, stopping=stopping, take_main=lambda: github_main.take(c, project, bus=app.flow.bus))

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
def test_without_githubs_main_nothing_is_read_or_merged(m, took):
    with m.app.flow.conn() as c:
        got = github_merge.step(c, m.app.flow.project(c, "demo"), m.tid, bus=m.app.flow.bus, memory=github_merge.Memory(),
                                runner=m, actor_type="human", actor_id="owner", auto_review=True, take_main=lambda: took)
    assert got == github_merge.Step("wait", "main") and m.calls == []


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
    m.before["pull"] = lambda: sql(m, f"UPDATE task SET {change}")
    assert m.step(later=120) == github_merge.Step("wait", "changed") and m.log() == [] and not m.merge_calls()


def test_a_stop_while_the_merge_call_runs_leaves_the_claim_for_later(m):
    def stop():
        with m.app.flow.conn() as c:
            stops.stop_work(c, "demo", m.tid)
            c.commit()

    m.step()
    m.before["merge"] = stop
    assert m.step(later=120) == github_merge.Step("held", "stopped")
    assert dict(m.row()) == {"status": "review", "forge_state": "merging"} and len(m.merge_calls()) == 1
    sql(m, "DELETE FROM stop_work")
    assert m.step().outcome == "done" and len(m.merge_calls()) == 1


def test_a_project_stop_that_the_way_back_sees_holds_the_step(m):
    m.step()
    m.merge_answer, m.merges_anyway = "gh: Bad gateway (HTTP 502)", True
    m.step(later=120)
    with m.app.flow.conn() as c:
        got = github_merge.step(c, m.app.flow.project(c, "demo"), m.tid, bus=m.app.flow.bus, memory=github_merge.Memory(),
                                runner=m, actor_type="human", actor_id="owner", auto_review=True,
                                take_main=lambda: {"outcome": "held"})
    assert got == github_merge.Step("held", "stopped") and m.row()["forge_state"] == "merging"


def test_a_task_sent_back_while_the_merge_call_runs_is_not_done(m):
    m.step()
    m.before["merge"] = lambda: sql(m, "UPDATE task SET status = 'building'")
    assert m.step(later=120) == github_merge.Step("stop", "not_in_review") and m.row()["status"] == "building"


def test_a_claimed_commit_that_is_not_what_github_merged_stops(m):
    m.merge_answer = "gh: Bad gateway (HTTP 502)"
    m.merge_now()
    m.merge()
    m.pull["head"] = {"sha": "b" * 40}
    assert m.step() == github_merge.Step("stop", "head_moved") and m.row()["forge_state"] == "merging"


def test_checks_that_change_start_the_quiet_time_again(m):
    m.step()
    m.runs.append(said() | {"id": 2, "name": "late"})
    assert m.step(later=120).why == "settling" and m.step(later=120).outcome == "done"


def test_a_no_answer_look_starts_the_quiet_time_again(m):
    m.step()
    m.fail["status"] = "gh: no (HTTP 502)"
    m.step(later=60)
    del m.fail["status"]
    assert m.step(later=60).why == "settling"


def test_a_stop_holds_the_step_before_any_call(m):
    with m.app.flow.conn() as c:
        stops.stop_work(c, "demo", m.tid)
        c.commit()
    assert m.step() == github_merge.Step("held", "stopped") and m.calls == []


def test_a_stop_that_comes_before_the_merge_call_gives_the_claim_back(m):
    class OnceClaimed:  # the server ends between the claim and the call
        def is_set(self):
            return m.row()["forge_state"] == "merging"

    m.step()
    assert m.step(later=120, stopping=OnceClaimed()).outcome == "held" and not m.merge_calls()
    assert m.row()["forge_state"] == "pr_ready" and m.log() == ["claimed", "stopped"]


def test_a_stop_that_comes_before_the_claim_claims_nothing(m):
    def stop():
        with m.app.flow.conn() as c:
            stops.stop_work(c, "demo", m.tid)
            c.commit()

    m.step()
    m.before["pull"] = stop
    assert m.step(later=120).outcome == "held" and m.log() == [] and not m.merge_calls()


@pytest.mark.parametrize("code", [405, 409, 422])
def test_a_refusal_gives_the_claim_back_and_keeps_githubs_words_in_the_log(m, code):
    m.merge_answer = f"gh: FAKE words of GitHub (HTTP {code})"
    assert m.merge_now() == github_merge.Step("stop", "refused")
    assert m.row()["forge_state"] == "pr_ready" and m.log() == ["claimed", "refused"]
    [row] = m.app.f.sql("SELECT detail FROM audit_event WHERE action = 'github merge' ORDER BY id DESC LIMIT 1")
    assert "FAKE words" in json.loads(row["detail"])["words"]


LOST = {"a server error": "gh: Bad gateway (HTTP 502)", "no status": "gh: connection reset",
        "a rate limit": "gh: API rate limit exceeded (HTTP 403)"}


@pytest.mark.parametrize("words", LOST.values(), ids=LOST)
def test_a_lost_answer_of_a_merge_that_happened_is_not_merged_twice(m, words):
    m.merge_answer, m.merges_anyway = words, True
    assert m.merge_now() == github_merge.Step("wait", "no_answer") and m.row()["forge_state"] == "merging"
    assert m.step() == github_merge.Step("done", "merged") and len(m.merge_calls()) == 1
    done(m)


def test_a_lost_answer_of_a_merge_that_did_not_happen_is_tried_again(m):
    m.merge_answer = "gh: Bad gateway (HTTP 502)"
    m.merge_now()
    m.merge_answer = None
    assert m.step() == github_merge.Step("done", "merged") and len(m.merge_calls()) == 2
    assert m.log() == ["claimed", "not merged", "claimed", "merged"]


def test_a_timeout_of_the_merge_call_keeps_the_claim(m):
    def slow(argv, **kw):
        if argv[2].endswith("/merge"):
            raise subprocess.TimeoutExpired(argv, 1)
        return m(argv, **kw)

    m.step()
    assert m.step(later=120, runner=slow).why == "no_answer" and m.row()["forge_state"] == "merging"


def test_a_claimed_pull_request_that_somebody_closed_stops(m):
    m.merge_answer = "gh: Bad gateway (HTTP 502)"
    m.merge_now()
    m.pull["state"] = "closed"
    m.reviews.clear()  # closed is said at once, not after the rest was read again
    assert m.step() == github_merge.Step("stop", "closed") and m.row()["forge_state"] == "pr_ready"


def test_the_task_is_not_done_while_main_cannot_take_the_merge(m):
    wanted = m.app.f.repo / "add.py"
    wanted.write_text("a person's file\n")  # git does not track it, and the merge writes there
    assert m.merge_now() == github_merge.Step("wait", "take_back")
    assert dict(m.row()) == {"status": "review", "forge_state": "merging"} and len(m.merge_calls()) == 1
    wanted.unlink()
    assert m.step().outcome == "done" and len(m.merge_calls()) == 1
    done(m)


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


def test_the_merge_check_is_not_run_again_while_github_is_waited_for(m, monkeypatch):
    from moshpit.flow import checks

    ran, real = [], checks.merged_with_main
    monkeypatch.setattr(checks, "merged_with_main", lambda *a, **k: (ran.append(1), real(*a, **k))[1])
    m.step()
    m.step(later=1)
    assert ran == [1]


def test_a_failed_merge_check_stops(m, monkeypatch):
    from moshpit.flow import checks

    monkeypatch.setattr(checks, "merged_with_main", lambda *a, **k: {"ok": False, "reason": "tests_fail"})
    assert m.step() == github_merge.Step("stop", "merge_check", ("tests_fail",)) and m.calls == []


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
