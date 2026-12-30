"""The step that merges the plan pull request. The pull request is opened by `plan_pr` over a real push; `gh` is fake and
merges in the bare server repository; GitHub's main is taken back by a real fetch into the project's repository."""

import json
import subprocess
import threading

import pytest

from moshpit.flow import plan_merge
from moshpit.flow.github_merge import Memory, Step
from tests.conftest import run_git
from tests.test_plan_pr import World
from tests.test_push_caller import needs_sandbox
from tests.test_push_task import w  # noqa: F401  (w is a fixture)

pytestmark = needs_sandbox
RECORD = ".moshpit/discovery/roadmap.yaml"
GREEN = {"id": 1, "name": "test", "status": "completed", "conclusion": "success"}


class Server:
    """The GitHub of `test_plan_pr`, with checks and the merge call."""

    def __init__(self, gh):
        self.gh, self.runs, self.merges = gh, [GREEN], []
        self.merge_answer = ""  # stderr of the merge call; with `merges_anyway` GitHub did it all the same
        self.merges_anyway = False
        self.checks_fail = False
        self.before: dict = {}

    def merge(self, number):
        pull = self.gh.pulls[number]["pull"]
        git = ["-c", "user.name=g", "-c", "user.email=g@localhost"]
        main = run_git(self.gh.server, "rev-parse", "refs/heads/main")
        tree = run_git(self.gh.server, "merge-tree", "--write-tree", main, pull["head"]["sha"])
        commit = run_git(self.gh.server, *git, "commit-tree", tree, "-p", main, "-p", pull["head"]["sha"], "-m", "m")
        run_git(self.gh.server, "update-ref", "refs/heads/main", commit)
        pull |= {"state": "closed", "merged": True, "merge_commit_sha": commit}
        return commit

    def __call__(self, argv, stdin=None, cwd=None, env=None):
        path = argv[2].split("?")[0]
        end = path.rsplit("/", 1)[-1]
        if end in self.before:
            self.before.pop(end)()

        def answer(out):
            return subprocess.CompletedProcess(argv, 0, json.dumps(out), "")

        if end == "merge":
            number = int(path.split("/")[-2])
            self.merges.append(json.loads(stdin))
            if self.merge_answer:
                if self.merges_anyway:
                    self.merge(number)
                return subprocess.CompletedProcess(argv, 1, "", self.merge_answer)
            return answer({"merged": True, "sha": self.merge(number)})
        pages = {"status": "statuses", "check-runs": "check_runs", "check-suites": "check_suites"}
        if end in pages:
            if self.checks_fail:
                return subprocess.CompletedProcess(argv, 1, "", "HTTP 502")
            items = self.runs if end == "check-runs" else []
            return answer([{"total_count": len(items), pages[end]: items}])
        return self.gh(argv, stdin=stdin, cwd=cwd, env=env)


class Merge(World):
    def __init__(self, w):  # noqa: F811
        super().__init__(w)
        self.server, self.now = Server(self.gh), [1000.0]
        self.memory = Memory(clock=lambda: self.now[0])
        self.took = None  # what `take_main` says instead of looking
        self.local_takes = True
        run_git(self.w.work, "reset", "-q", "--hard", self.w.first)  # only a record on top of GitHub's main
        self.sha = self.commit_at(RECORD)

    def commit_all(self):
        run_git(self.w.work, "add", "-A")
        run_git(self.w.work, "commit", "-q", "-m", "plan")
        return run_git(self.w.work, "rev-parse", "HEAD")

    def commit_at(self, path):
        (self.w.work / path).parent.mkdir(parents=True, exist_ok=True)
        (self.w.work / path).write_text("x\n")
        return self.commit_all()

    def take_main(self):
        """What `github_main.take` does when nothing is in the way: GitHub's main joins the project's main."""
        if self.took:
            return self.took
        run_git(self.w.work, "fetch", "-q", str(self.w.server), "main")
        head = run_git(self.w.work, "rev-parse", "FETCH_HEAD")
        if self.local_takes:
            run_git(self.w.work, "merge", "-q", "--no-edit", "FETCH_HEAD")
        return {"outcome": "taken", "commit": head}

    def step(self, later=0, on=True, stopping=None):
        self.now[0] += later
        return plan_merge.merge_plan_pr(self.w.conn, self.w.project, memory=self.memory, take_main=self.take_main,
                                        merge_on_github=on, runner=self.server, stopping=stopping)

    def merge_now(self):
        self.step()  # the first look starts the quiet time
        return self.step(later=120)

    def log(self):
        return [r["outcome"] for r in reversed(self.records())]


@pytest.fixture
def m(w):  # noqa: F811
    world = Merge(w)
    assert world.open() == Step("done", "opened")
    return world


def test_a_pull_request_of_records_is_merged_and_done_once_main_is_back(m):
    assert m.step() == Step("wait", "settling") and not m.server.merges
    assert m.step(later=120) == Step("done", "merged")
    assert m.server.merges == [{"sha": m.sha, "merge_method": "merge"}]
    assert m.log() == ["opened", "claimed", "merged"]
    merged = m.gh.pulls[1]["pull"]["merge_commit_sha"]
    run_git(m.w.work, "merge-base", "--is-ancestor", merged, "main")
    assert m.step() == Step("wait", "nothing")
    assert m.open() == Step("wait", "nothing")


def test_a_step_that_only_looks_sends_no_merge_call_and_takes_a_merge_a_person_made(m):
    def look(later=0):
        m.now[0] += later
        return plan_merge.merge_plan_pr(m.w.conn, m.w.project, memory=m.memory, take_main=m.take_main,
                                        merge_on_github=True, runner=m.server, look_only=True)

    assert look() == Step("wait", "not_merged") and look(later=120) == Step("wait", "not_merged")
    assert not m.server.merges and m.log() == ["opened"]
    m.server.merge(1)
    assert look() == Step("done", "merged") and not m.server.merges and m.log() == ["opened", "merged"]
    run_git(m.w.work, "merge-base", "--is-ancestor", m.gh.pulls[1]["pull"]["merge_commit_sha"], "main")


def test_the_switch_is_off_unless_the_caller_says_so(m):
    calls = len(m.gh.calls)
    out = plan_merge.merge_plan_pr(m.w.conn, m.w.project, memory=m.memory, take_main=m.take_main, runner=m.server)
    assert out == Step("wait", "off") and len(m.gh.calls) == calls


def test_without_a_pull_request_there_is_nothing_to_merge(w):  # noqa: F811
    assert Merge(w).step() == Step("wait", "no_pull_request")


@pytest.mark.parametrize("path", [".moshpit/project.yaml", ".moshpit/gates.yaml", ".moshpit/agents/a.md",
                                  ".moshpit/roles/r.md", ".moshpit/decisions.md.bak", ".moshpit/design", "app.py",
                                  "docs/.moshpit/discovery/x.md"])
def test_any_other_file_waits_for_a_person(m, path):
    m.gh.close(1)
    m.commit_at(path)
    assert m.open() == Step("done", "opened")
    out = m.merge_now()
    assert (out.outcome, out.why) == ("stop", "person") and path in out.names
    assert not m.server.merges and m.log()[-1] == "opened"


@pytest.mark.parametrize("path", [".moshpit/decisions.md", ".moshpit/discovery/brief.md",
                                  ".moshpit/design/v1/screens.yaml", ".moshpit/specs/P1.md", ".moshpit/roadmap.yaml"])
def test_a_record_is_merged(m, path):
    m.gh.close(1)
    m.commit_at(path)
    m.open()
    assert m.merge_now() == Step("done", "merged")


@pytest.mark.parametrize("kind", ["link", "program"])
def test_a_link_or_a_program_among_the_records_waits_for_a_person(m, kind):
    m.gh.close(1)
    at = m.w.work / ".moshpit" / "discovery"
    at.mkdir(parents=True, exist_ok=True)
    if kind == "link":
        (at / "x.md").symlink_to("../gates.yaml")
    else:
        (at / "x.md").write_text("x\n")
        (at / "x.md").chmod(0o755)
    m.commit_all()
    m.open()
    assert m.merge_now().why == "person" and not m.server.merges


def test_a_conflict_with_github_waits_for_a_person(m):
    m.took = None
    tree_file = m.w.dir / "other"
    run_git(m.w.dir, "clone", "-q", str(m.w.server), str(tree_file))
    (tree_file / RECORD).parent.mkdir(parents=True)
    (tree_file / RECORD).write_text("other\n")
    run_git(tree_file, "add", "-A")
    run_git(tree_file, "-c", "user.name=g", "-c", "user.email=g@localhost", "commit", "-q", "-m", "on github")
    run_git(tree_file, "push", "-q", "origin", "main")
    m.local_takes = False
    out = m.merge_now()
    assert (out.outcome, out.why, out.names) == ("stop", "conflict", (RECORD,)) and not m.server.merges


@pytest.mark.parametrize("change,why", [
    ({"state": "closed"}, ("stop", "closed")), ({"head": {"sha": "a" * 40}}, ("stop", "head_moved")),
    ({"base": {"ref": "other"}}, ("stop", "base")), ({"draft": True}, ("wait", "draft"))])
@pytest.mark.parametrize("when", ["first read", "last read"])
def test_a_pull_request_that_is_not_as_opened_is_not_merged(m, change, why, when):
    def alter():
        m.gh.pulls[1]["pull"].update(change)
    if when == "first read":
        alter()
    else:
        m.step()
        m.server.before["main"] = alter  # read after the checks, before the second read of the pull request
    out = m.step(later=120)
    assert (out.outcome, out.why) == why and not m.server.merges


@pytest.mark.parametrize("took,out", [(None, Step("wait", "main")), ({"outcome": "refused"}, Step("wait", "main")),
                                      ({"outcome": "held"}, Step("held", "stopped"))])
def test_without_githubs_main_nothing_is_merged(m, took, out):
    m.take_main = lambda: took
    assert m.step() == out and not m.server.merges


def test_a_github_main_that_moved_after_the_look_waits(m):
    def move():
        tree = run_git(m.w.server, "rev-parse", "refs/heads/main^{tree}")
        new = run_git(m.w.server, "-c", "user.name=g", "-c", "user.email=g@localhost", "commit-tree", tree, "-p",
                      m.w.first, "-m", "new")
        run_git(m.w.server, "update-ref", "refs/heads/main", new)
    m.step()
    m.server.before["main"] = move
    assert m.step(later=120) == Step("wait", "main") and not m.server.merges


@pytest.mark.parametrize("runs,out", [
    ([GREEN | {"conclusion": "failure"}], Step("stop", "failed", ("test",))),
    ([GREEN | {"status": "in_progress"}], Step("wait", "running", ("test",))),
    ([], Step("wait", "empty"))])
def test_the_checks_decide(m, runs, out):
    m.server.runs = runs
    assert m.merge_now() == out and not m.server.merges


def test_an_empty_list_passes_when_a_person_signed_that_there_are_no_checks(m):
    m.configure(no_checks={"by": "po", "at": "2026-01-01"})
    m.server.runs = []
    assert m.merge_now() == Step("done", "merged")


def test_checks_that_cannot_be_read_start_the_quiet_time_again(m):
    m.step()
    m.server.checks_fail = True
    assert m.step(later=120) == Step("wait", "unreadable")
    m.server.checks_fail = False
    assert m.step() == Step("wait", "settling")


@pytest.mark.parametrize("change", ["off", "repo", "no_checks"])
def test_the_settings_are_read_again_before_the_claim(m, change):
    signed = {"no_checks": {"by": "po", "at": "2026-01-01"}}
    if change == "no_checks":
        m.configure(**signed)
        m.server.runs = []
    m.step()

    def alter():
        if change == "off":
            m.w.sql("UPDATE project SET autonomy = 'supervised'")
        elif change == "repo":
            path = m.w.data / "integrations.yaml"
            path.write_text(path.read_text().replace("acme/repo", "acme/other"))
        else:
            m.configure()
    m.server.before["main"] = alter
    assert m.step(later=120) == Step("wait", "off") and not m.server.merges
    assert m.log() == ["opened"]


@pytest.mark.parametrize("when", ["before", "server", "claim"])
def test_a_stop_merges_nothing(m, when):
    stopping = threading.Event()
    pause = "INSERT INTO dispatch_state (project_id, paused_at) VALUES ('p', 't')"
    if when == "before":
        m.w.sql(pause)
    elif when == "server":
        stopping.set()
    else:
        m.step()
        m.server.before["main"] = lambda: m.w.sql(pause)
    assert m.step(later=120, stopping=stopping) == Step("held", "stopped")
    assert not m.server.merges and m.log() == ["opened"]


def test_a_pause_during_the_last_read_makes_no_claim(m):
    m.step()
    pause = "INSERT INTO dispatch_state (project_id, paused_at) VALUES ('p', 't')"
    m.server.before["main"] = lambda: m.server.before.update({"1": lambda: m.w.sql(pause)})  # the second read of #1
    assert m.step(later=120) == Step("held", "stopped")
    assert not m.server.merges and m.log() == ["opened"]


def test_a_stop_at_the_merge_call_gives_the_claim_back(m):
    m.step()
    m.w.sql("CREATE TRIGGER pause_at_claim AFTER INSERT ON audit_event WHEN json_extract(NEW.detail, '$.outcome') ="
            " 'claimed' BEGIN INSERT INTO dispatch_state (project_id, paused_at) VALUES ('p', 't'); END")
    assert m.step(later=120) == Step("held", "stopped")
    assert not m.server.merges and m.log() == ["opened", "claimed", "released"]


def test_a_refused_merge_gives_the_claim_back(m):
    m.server.merge_answer = "HTTP 405: Merge commits are not allowed"
    assert m.merge_now() == Step("stop", "refused")
    assert m.log() == ["opened", "claimed", "released"]
    assert "not allowed" in m.records()[0]["words"]


@pytest.mark.parametrize("merged", [True, False])
def test_a_lost_answer_keeps_the_claim_and_the_next_step_asks_github(m, merged):
    m.server.merge_answer, m.server.merges_anyway = "HTTP 502", merged
    assert m.merge_now() == Step("wait", "no_answer") and m.log() == ["opened", "claimed"]
    m.server.merge_answer = ""
    out = m.step()
    if merged:
        assert out == Step("done", "merged") and len(m.server.merges) == 1
        assert m.log() == ["opened", "claimed", "merged"]
    else:
        assert m.log()[:3] == ["opened", "claimed", "released"]


def test_a_merge_by_a_person_is_taken_back(m):
    m.server.merge(1)
    assert m.step() == Step("done", "merged") and not m.server.merges


@pytest.mark.parametrize("how", ["not in main", "held"])
def test_a_merge_is_done_only_once_main_has_it(m, how):
    m.server.merge(1)
    if how == "held":
        m.took = {"outcome": "held"}
        assert m.step() == Step("held", "stopped")
    else:
        m.local_takes = False
        assert m.step() == Step("wait", "take_back")
    assert m.log() == ["opened"]
    m.took, m.local_takes = None, True
    assert m.step() == Step("done", "merged")


def test_a_github_that_does_not_answer_waits(m):
    m.gh.fail = "GET pull"
    assert m.step() == Step("wait", "github")


def test_a_pull_request_of_another_repository_is_not_this_projects(m):
    path = m.w.data / "integrations.yaml"
    path.write_text(path.read_text().replace("acme/repo", "acme/other"))
    calls = len(m.gh.calls)
    assert m.step() == Step("wait", "no_pull_request") and len(m.gh.calls) == calls


def test_a_switch_off_during_the_last_read_makes_no_claim(m):
    m.step()
    off = "UPDATE project SET autonomy = 'supervised'"
    m.server.before["main"] = lambda: m.server.before.update({"1": lambda: m.w.sql(off)})  # the second read of #1
    assert m.step(later=120) == Step("wait", "changed")
    assert not m.server.merges and m.log() == ["opened"]


def test_a_switch_off_at_the_merge_call_gives_the_claim_back(m):
    m.step()
    m.w.sql("CREATE TRIGGER off_at_claim AFTER INSERT ON audit_event WHEN json_extract(NEW.detail, '$.outcome') ="
            " 'claimed' BEGIN UPDATE project SET autonomy = 'supervised'; END")
    assert m.step(later=120) == Step("wait", "off")
    assert not m.server.merges and m.log() == ["opened", "claimed", "released"]


def test_a_main_branch_that_git_cannot_read_waits_for_it(m):
    m.server.merge(1)
    m.w.project["main_branch"] = "gone"
    m.gh.pulls[1]["pull"]["base"] = {"ref": "gone"}
    assert m.step() == Step("wait", "main")


@pytest.mark.parametrize("path", [".moshpit/discovery/sources.yaml", ".moshpit/discovery/question-bank.yaml",
                                  ".moshpit/design/v1/.vscode/tasks.json", ".moshpit/specs/.envrc",
                                  ".moshpit/specs/.claude/settings.json", ".moshpit/design/mise.toml",
                                  ".moshpit/discovery/Sources.yaml", ".moshpit/discovery/Question-Bank.YAML",
                                  ".moshpit/discovery/CLAUDE.md", ".moshpit/design/v1/AGENTS.md",
                                  ".moshpit/specs/gemini.md", ".moshpit/specs/.cursorrules"])
def test_a_setting_among_the_records_waits_for_a_person(m, path):
    m.gh.close(1)
    m.commit_at(path)
    m.open()
    assert m.step().why == "person" and not m.server.merges


def test_a_person_who_merged_into_another_branch_is_told(m):
    m.gh.pulls[1]["pull"] |= {"state": "closed", "merged": True, "merge_commit_sha": "a" * 40,
                              "base": {"ref": "develop"}}
    assert m.step() == Step("stop", "base") and m.log() == ["opened"]
