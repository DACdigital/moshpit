"""The step that opens the plan pull request. The server, the fake ssh and the mirror are those of the task push tests; `gh`
is fake and reads that server. Keys and tokens are FAKE. No network."""

import json
import subprocess
import threading
import urllib.parse

import pytest
import yaml

from moshpit import audit
from moshpit.flow import plan_pr
from moshpit.flow.github_merge import Step
from tests.conftest import run_git
from tests.forge_helpers import write_token
from tests.test_push_caller import needs_sandbox
from tests.test_push_plan import Plan
from tests.test_push_task import w  # noqa: F401  (w is a fixture)

pytestmark = needs_sandbox
REMOTE = "git@github.com:acme/repo.git"


class GitHub:
    """The pull requests of one repository, and its `main`, which is the bare server's."""

    def __init__(self, server):
        self.server, self.pulls, self.calls = server, {}, []
        self.fail = ""  # the method and kind of call that fails, e.g. "POST pulls"
        self.junk = False  # the create call answers with nothing
        self.before: dict = {}

    def __call__(self, argv, stdin=None, cwd=None, env=None):
        assert argv[:2] == ["gh", "api"], argv
        path, _, query = argv[2].partition("?")
        last = path.rsplit("/", 1)[-1]
        kind = "branch" if "/git/ref/" in path else "pull" if last.isdigit() else "pulls"
        call = f"{'POST' if 'POST' in argv else 'GET'} {kind}"
        self.calls.append(call)
        if call in self.before:
            self.before.pop(call)()

        def answer(out):
            return subprocess.CompletedProcess(argv, 0, json.dumps(out), "")

        if call == self.fail:
            return subprocess.CompletedProcess(argv, 1, "", "HTTP 502")
        if kind == "branch":
            sha = run_git(self.server, "rev-parse", "refs/heads/main")
            return answer({"ref": "refs/heads/main", "object": {"sha": sha}})
        if kind == "pull":
            return answer(self.pulls[int(last)]["pull"])
        if call == "GET pulls":
            asked = urllib.parse.parse_qs(query)
            head = asked["head"][0].removeprefix("acme:")
            return answer([{"number": n} for n, p in self.pulls.items() if p["branch"] == head
                           and asked["state"][0] in ("all", p["pull"]["state"])
                           and asked.get("base", [p["pull"]["base"]["ref"]])[0] == p["pull"]["base"]["ref"]])
        if self.junk:
            return answer({})
        sent = json.loads(stdin)
        number = len(self.pulls) + 1
        sha = run_git(self.server, "rev-parse", f"refs/heads/{sent['head']}")
        self.pulls[number] = {"branch": sent["head"], "sent": sent, "pull": {
            "state": "open", "draft": False, "merged": False, "merge_commit_sha": None, "head": {"sha": sha},
            "base": {"ref": sent["base"]}}}
        return answer({"number": number})

    def close(self, number, merged=False):
        pull = self.pulls[number]["pull"]
        pull |= {"state": "closed", "merged": merged, "merge_commit_sha": pull["head"]["sha"] if merged else None}
        if merged:
            run_git(self.server, "update-ref", "refs/heads/main", pull["head"]["sha"])


class World(Plan):
    def __init__(self, w):  # noqa: F811
        super().__init__(w)
        write_token(w.data)
        self.configure()
        self.gh = GitHub(w.server)

    def configure(self, **forge):
        push = {"remote": REMOTE, "key": self.w.key}
        section = {"kind": "github", "host": "github.com", "token": "acme", "approved": {"by": "po", "at": "2026-01-01"},
                   **forge}
        (self.w.data / "integrations.yaml").write_text(yaml.safe_dump({"p": {"push": push, "forge": section}}))

    def open(self, on=True, stopping=None):
        return plan_pr.open_plan_pr(self.w.conn, self.w.project, merge_on_github=on, runner=self.gh, stopping=stopping)

    def records(self):
        return [e["detail"] for e in audit.list_events(self.w.conn, "p")[0] if e["action"] == "plan pr"]


@pytest.fixture
def p(w):  # noqa: F811
    return World(w)


def test_the_switch_is_off_unless_the_caller_says_so(p):
    out = plan_pr.open_plan_pr(p.w.conn, p.w.project, runner=p.gh)
    assert out == Step("wait", "off") and not p.gh.calls
    p.nothing_sent()


@pytest.mark.parametrize("off", ["supervised", "no forge section", "not approved"])
def test_a_project_that_opens_no_pull_request_sends_nothing(p, off):
    if off == "supervised":
        p.w.sql("UPDATE project SET autonomy = 'supervised'")
    elif off == "no forge section":
        p.w.configure(remote=REMOTE, branches=None, task_branches=None)
    else:
        p.configure(approved=None)
    assert p.open() == Step("wait", "off") and not p.gh.calls
    p.nothing_sent()


def test_the_head_of_main_is_pushed_as_plan_1_and_a_pull_request_is_opened(p):
    head = p.commit("app.py", "print(1)\n")  # not a plan file: a person merges it, and it is opened all the same
    assert p.open() == Step("done", "opened")
    assert p.w.refs() == {"refs/heads/main": p.w.first, "refs/heads/plan/1": head}
    sent = p.gh.pulls[1]["sent"]
    assert (sent["head"], sent["base"], sent["draft"]) == ("plan/1", "main", False)
    assert sent["title"] == "moshpit: plan files (plan/1)" and ".moshpit/" in sent["body"]
    assert p.records() == [{"outcome": "opened", "repo": "acme/repo", "number": 1, "pr": 1, "commit": head}]


def test_while_the_pull_request_is_open_no_other_is_made(p):
    p.open()
    p.commit(".moshpit/more.md", "more\n")
    assert p.open() == Step("wait", "open")
    assert list(p.w.refs()) == ["refs/heads/main", "refs/heads/plan/1"] and len(p.gh.pulls) == 1


def test_after_a_merge_the_next_change_goes_to_plan_2(p):
    p.open()
    p.gh.close(1, merged=True)
    assert p.open() == Step("wait", "merged")
    head = p.commit(".moshpit/more.md", "more\n")
    assert p.open() == Step("done", "opened")
    assert p.w.refs()["refs/heads/plan/2"] == head and p.gh.pulls[2]["sent"]["head"] == "plan/2"


def test_a_closed_pull_request_is_not_opened_again_for_the_same_commit(p):
    p.open()
    p.gh.close(1)
    assert p.open() == Step("stop", "closed") and len(p.gh.pulls) == 1
    p.commit(".moshpit/more.md", "more\n")
    assert p.open() == Step("done", "opened") and p.gh.pulls[2]["branch"] == "plan/2"


def test_a_squash_merge_that_main_has_not_joined_makes_no_second_pull_request(p):
    p.open()
    repo = p.w.project["repo_path"]
    base = run_git(p.w.server, "rev-parse", "refs/heads/main")
    squash = run_git(repo, "commit-tree", run_git(repo, "rev-parse", "main^{tree}"), "-p", base, "-m", "squash")
    run_git(repo, "push", "-q", str(p.w.server), f"{squash}:refs/heads/main")
    p.gh.pulls[1]["pull"] |= {"state": "closed", "merged": True, "merge_commit_sha": squash}
    assert p.open() == Step("wait", "merged") and len(p.gh.pulls) == 1


def test_a_lost_answer_and_a_changed_base_make_no_second_pull_request(p):
    lose_the_answer(p)
    p.gh.pulls[1]["pull"]["base"] = {"ref": "develop"}
    p.commit(".moshpit/more.md", "more\n")
    assert p.open() == Step("stop", "base") and len(p.gh.pulls) == 1


def test_a_merge_into_another_branch_is_told(p):
    p.open()
    p.gh.pulls[1]["pull"] |= {"state": "closed", "merged": True, "merge_commit_sha": "a" * 40,
                              "base": {"ref": "develop"}}
    assert p.open() == Step("stop", "base") and len(p.gh.pulls) == 1
    p.commit(".moshpit/more.md", "more\n")
    assert p.open() == Step("done", "opened") and p.gh.pulls[2]["branch"] == "plan/2"


def test_a_lost_answer_finds_the_newest_pull_request_of_the_branch(p):
    lose_the_answer(p)
    first = p.gh.pulls[1]
    p.gh.pulls[2] = {**first, "pull": dict(first["pull"])}  # a person closed the first and opened it anew
    p.gh.close(1)
    p.commit(".moshpit/more.md", "more\n")
    assert p.open() == Step("wait", "open") and len(p.gh.pulls) == 2
    assert [r["pr"] for r in p.records()] == [2]


def test_a_main_that_github_has_sends_nothing(p):
    run_git(p.w.work, "reset", "-q", "--hard", p.w.first)
    assert p.open() == Step("wait", "nothing") and not p.records()
    p.nothing_sent()


def test_a_github_main_the_project_does_not_have_waits(p):
    tree = run_git(p.w.server, "rev-parse", "refs/heads/main^{tree}")
    other = run_git(p.w.server, "-c", "user.name=g", "-c", "user.email=g@localhost", "commit-tree", tree, "-p",
                    p.w.first, "-m", "on github")
    run_git(p.w.server, "update-ref", "refs/heads/main", other)
    assert p.open() == Step("wait", "main") and not p.records()
    assert list(p.w.refs()) == ["refs/heads/main"]


@pytest.mark.parametrize("call", ["GET branch", "GET pulls", "POST pulls"])
def test_a_github_that_does_not_answer_waits_and_the_next_step_opens_it(p, call):
    p.gh.fail = call
    assert p.open() == Step("wait", "github") and not p.records()
    p.gh.fail = ""
    assert p.open() == Step("done", "opened") and p.gh.pulls[1]["branch"] == "plan/1"


def test_an_answer_that_is_not_understood_waits(p):
    p.gh.junk = True
    assert p.open() == Step("wait", "github") and not p.records()


def test_a_token_file_that_cannot_be_used_waits(p):
    write_token(p.w.data, value="two\nlines\n")  # only reading it finds this
    assert p.open() == Step("wait", "github")
    p.nothing_sent()


def test_a_branch_that_was_pushed_without_a_pull_request_is_left_when_main_moves(p):
    p.gh.fail = "POST pulls"
    p.open()
    p.gh.fail = ""
    head = p.commit(".moshpit/more.md", "more\n")
    assert p.open() == Step("done", "opened")
    assert p.w.refs()["refs/heads/plan/2"] == head


def test_a_pushed_branch_that_was_deleted_is_not_made_again(p):
    p.gh.fail = "POST pulls"
    p.open()
    p.gh.fail = ""
    run_git(p.w.server, "update-ref", "-d", "refs/heads/plan/1")
    assert p.open() == Step("done", "opened")
    assert list(p.w.refs()) == ["refs/heads/main", "refs/heads/plan/2"]


def test_a_refused_push_does_not_move_the_number_on(p):
    p.commit(".moshpit/key.md", "ghp_" + "a1" * 18 + "\n")
    p.open()
    run_git(p.w.work, "reset", "-q", "--hard", p.sha)
    assert p.open() == Step("done", "opened") and p.gh.pulls[1]["branch"] == "plan/1"


def test_a_pause_during_the_push_holds(p):
    p.gh.before["GET branch"] = lambda: p.w.sql("INSERT INTO dispatch_state (project_id, paused_at) VALUES ('p', 't')")
    assert p.open() == Step("held", "stopped")
    assert not p.gh.pulls
    p.nothing_sent()


def test_a_number_that_someone_else_took_is_passed_over(p):
    run_git(p.w.work, "push", "-q", str(p.w.server), f"{p.w.first}:refs/heads/plan/1")
    assert p.open() == Step("done", "opened") and p.gh.pulls[1]["branch"] == "plan/2"


def test_it_gives_up_after_five_taken_numbers(p):
    for n in range(1, 7):
        run_git(p.w.work, "push", "-q", str(p.w.server), f"{p.w.first}:refs/heads/plan/{n}")
    out = p.open()
    assert (out.outcome, out.why) == ("stop", "plan_branch_taken") and not p.gh.pulls
    assert sorted(r["number"] for r in p.rows()) == [1, 2, 3, 4, 5]


def test_what_the_push_refuses_is_told(p):
    p.commit(".moshpit/key.md", "ghp_" + "a1" * 18 + "\n")
    out = p.open()
    assert (out.outcome, out.why) == ("stop", "credential") and "credential" in out.names[0]
    assert not p.gh.pulls


def test_a_push_that_failed_waits(p):
    p.gh.before["GET branch"] = lambda: (p.w.dir / "ssh").write_text("#!/bin/sh\nexit 1\n")
    out = p.open()
    assert out.outcome in ("wait", "stop") and out.why != "github" and out.names and not p.gh.pulls


@pytest.mark.parametrize("stop", ["paused", "server"])
def test_a_stop_sends_nothing_and_writes_no_row(p, stop):
    stopping = threading.Event()
    if stop == "server":
        stopping.set()
    else:
        p.w.sql("INSERT INTO dispatch_state (project_id, paused_at) VALUES ('p', 't')")
    assert p.open(stopping=stopping) == Step("held", "stopped") and not p.gh.calls
    assert not p.rows()
    p.nothing_sent()


def test_a_stop_after_the_push_opens_no_pull_request(p):
    stopping = threading.Event()
    p.gh.before["GET pulls"] = stopping.set
    assert p.open(stopping=stopping) == Step("held", "stopped")
    assert not p.gh.pulls and not p.records()


def test_a_stop_during_the_push_holds(p):
    stopping = threading.Event()
    p.gh.before["GET branch"] = stopping.set  # after this call was asked for: the push sees the stop
    assert p.open(stopping=stopping) == Step("held", "stopped")
    assert not p.gh.pulls
    p.nothing_sent()


def lose_the_answer(p):
    """The create call works and its answer does not arrive."""
    def lost(argv, stdin=None, cwd=None, env=None):
        r = p.gh(argv, stdin=stdin, cwd=cwd, env=env)
        return subprocess.CompletedProcess(argv, 1, "", "HTTP 502") if "POST" in argv else r
    assert plan_pr.open_plan_pr(p.w.conn, p.w.project, merge_on_github=True, runner=lost) == Step("wait", "github")


def test_a_lost_answer_and_a_newer_main_make_no_second_pull_request(p):
    lose_the_answer(p)
    head = p.gh.pulls[1]["pull"]["head"]["sha"]
    p.commit(".moshpit/more.md", "more\n")
    assert p.open() == Step("wait", "open") and len(p.gh.pulls) == 1
    assert p.records() == [{"outcome": "opened", "repo": "acme/repo", "number": 1, "pr": 1, "commit": head}]


def test_a_found_pull_request_that_somebody_changed_is_not_recorded(p):
    lose_the_answer(p)
    p.gh.pulls[1]["pull"]["head"] = {"sha": "a" * 40}
    assert p.open() == Step("stop", "head_moved") and not p.records()


def test_a_lost_answer_and_a_closed_pull_request_is_not_opened_again(p):
    lose_the_answer(p)
    p.gh.close(1)
    assert p.open() == Step("stop", "closed") and len(p.gh.pulls) == 1


def test_a_lost_answer_of_a_later_branch_is_found_too(p):
    p.open()
    p.gh.close(1, merged=True)
    p.commit(".moshpit/more.md", "more\n")
    lose_the_answer(p)
    p.commit(".moshpit/third.md", "third\n")
    assert p.open() == Step("wait", "open") and len(p.gh.pulls) == 2
    assert [r["pr"] for r in p.records()] == [2, 1]


@pytest.mark.parametrize("off", ["supervised", "not approved"])
def test_a_project_switched_off_during_the_push_opens_no_pull_request(p, off):
    p.gh.before["GET pulls"] = (lambda: p.w.sql("UPDATE project SET autonomy = 'supervised'")) if off == "supervised" \
        else (lambda: p.configure(approved=None))
    assert p.open() == Step("wait", "off")
    assert not p.gh.pulls and not p.records()


@pytest.mark.parametrize("wrong", ["base", "head"])
def test_an_open_pull_request_of_the_branch_that_is_not_as_asked_is_not_recorded(p, wrong):
    def someone():
        p.gh.pulls[1] = {"branch": "plan/1", "sent": {}, "pull": {
            "state": "open", "draft": False, "merged": False, "merge_commit_sha": None,
            "head": {"sha": "a" * 40 if wrong == "head" else p.sha},
            "base": {"ref": "other" if wrong == "base" else "main"}}}
    p.gh.before["GET pulls"] = someone
    assert p.open() == Step("stop", "base" if wrong == "base" else "head_moved")
    assert not p.records()


def test_a_main_branch_that_git_cannot_read_waits(p):
    p.w.project["main_branch"] = "gone"
    assert p.open() == Step("wait", "main")
    p.nothing_sent()
