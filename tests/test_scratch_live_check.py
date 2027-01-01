"""The live-test script is run by hand against GitHub, so no test here touches the network, a token or a real
project: every git and gh call goes to one fake runner, and the folder is a temporary one."""

import json
import subprocess

import pytest

from tools import scratch_live_check as slc

HEAD = "a1" * 20
PROBE = "b2" * 20
URL = "git@github.com:acme/scratch.git"
REPO = "acme/scratch"
TOKEN_SHAPED = "ghp_" + "FAKE" * 12  # built from parts: never a real token


class FakeRunner:
    """Stands in for git and gh; every call is recorded in `calls`.

    The knobs are the answers and the refusals: `clone`, `origin`, `empty`, `dirty`, `status_code`, `lsremote_code`,
    `commits`, `push_fails` and `head` belong to the first two points, `pr_code`, `pr_answer` and `ready_code` to the
    third, `checks_after`, `check_runs_code`, `read_body` and `reads_fail` to the fourth and fifth, `merge_code`,
    `compare_code` and `compare_status` to the last. A failing call puts TOKEN_SHAPED in its stderr, so a test can
    prove no printed line carries it. `head_out` and `compare_out` are the stdout a failing call still prints, which
    is why the exit code is checked beside the text. `hang` is a fragment of the argv a call never answers: the child
    exceeds its timeout instead, which is a different failure from a non-zero exit. `commits` is how many commits the
    folder already holds and `commits_code` a count that cannot be read; `ready_code` is the answer of the `gh pr
    ready` call that takes the pull request out of draft."""

    def __init__(self, *, clone=True, origin=URL, empty=True, dirty=False, status_code=0, lsremote_code=0,
                 commits=0, commits_code=0, push_fails=(), head=HEAD, head_code=0, head_out="", pr_code=0,
                 pr_answer=None, ready_code=0, checks_after=1, check_runs_code=0, read_body=None, reads_fail=False,
                 merge_code=0, compare_code=0, compare_out="", compare_status="ahead", hang=None):
        self.clone, self.origin, self.empty, self.dirty = clone, origin, empty, dirty
        self.status_code, self.lsremote_code = status_code, lsremote_code
        self.commits, self.commits_code = commits, commits_code
        self.push_fails = push_fails
        self.head, self.head_code, self.head_out = head, head_code, head_out
        self.pr_code, self.pr_answer, self.ready_code = pr_code, pr_answer, ready_code
        self.checks_after, self.check_runs_code = checks_after, check_runs_code
        self.read_body, self.reads_fail = read_body, reads_fail
        self.merge_code, self.compare_code = merge_code, compare_code
        self.compare_out, self.compare_status = compare_out, compare_status
        self.hang = hang
        self.calls = []
        self.reads = 0
        self.pushes = 0

    def __call__(self, argv):
        self.calls.append(list(argv))
        if self.hang and self.hang in " ".join(argv):
            raise subprocess.TimeoutExpired(argv, 120)
        if argv[0] == "git":
            return self._git(argv)
        if argv[:2] == ["gh", "api"]:
            return self._gh(argv)
        if argv[:2] == ["gh", "pr"] and argv[2] == "ready":
            return (0, "", "") if not self.ready_code else (1, "", f"gh: blocked {TOKEN_SHAPED}")
        raise AssertionError(f"unexpected command {argv}")

    def _git(self, argv):
        args = argv[3:]  # after git -C <folder>
        if args[:2] == ["rev-parse", "--git-dir"]:
            return (0, ".git\n", "") if self.clone else (128, "", "fatal: not a git repository")
        if args[:2] == ["rev-list", "--all"]:
            return (1, "", "fatal: bad revision") if self.commits_code else (0, f"{self.commits}\n", "")
        if args[:2] == ["remote", "get-url"]:
            return (0, self.origin + "\n", "") if self.origin else (2, "", "fatal: no such remote")
        if args[:1] == ["status"]:
            if self.status_code:
                return 1, "", "fatal: not a git repository"
            return 0, (" M LIVE-CHECK.md\n" if self.dirty else ""), ""
        if args[:1] == ["ls-remote"]:
            if self.lsremote_code:
                return 1, "", "fatal: could not read from remote repository"
            return 0, ("" if self.empty else f"{HEAD}\trefs/heads/main\n"), ""
        if args[:2] == ["rev-parse", "HEAD"]:
            return (1, self.head_out, "fatal: bad revision") if self.head_code else (0, self.head + "\n", "")
        if args[:1] == ["push"]:
            self.pushes += 1
            return (1, "", f"gh: rejected {TOKEN_SHAPED}") if self.pushes in self.push_fails else (0, "", "")
        return 0, "", ""

    def _gh(self, argv):
        url = next(x for x in argv if x.startswith("repos/"))
        reads = url.endswith(("/check-runs", "/check-suites", "/status"))
        if self.reads_fail and reads:
            return 1, "", f"gh: something went wrong {TOKEN_SHAPED}"
        if self.read_body is not None and reads:
            return 0, self.read_body, ""
        if url == f"repos/{REPO}/pulls":
            if self.pr_code:
                return 1, "", f"gh: Validation Failed {TOKEN_SHAPED}"
            return 0, self.pr_answer or json.dumps({"number": 7, "head": {"sha": PROBE}}), ""
        if url.endswith("/check-runs"):
            self.reads += 1
            if self.check_runs_code:
                return 1, "", f"gh: Resource not accessible (HTTP {self.check_runs_code}) {TOKEN_SHAPED}"
            return 0, json.dumps({"total_count": 1 if self.reads >= self.checks_after else 0}), ""
        if url.endswith("/check-suites"):
            return 0, json.dumps({"total_count": 1 if self.reads >= self.checks_after else 0}), ""
        if url.endswith("/status"):
            return 0, json.dumps({"state": "success", "statuses": []}), ""
        if url.endswith("/merge"):
            return (0, "{}", "") if not self.merge_code else (1, "", f"gh: Merge blocked (HTTP 405) {TOKEN_SHAPED}")
        if url.startswith(f"repos/{REPO}/compare/"):
            return ((0, self.compare_status + "\n", "") if not self.compare_code
                    else (1, self.compare_out, f"gh: Not Found {TOKEN_SHAPED}"))
        raise AssertionError(f"unexpected gh call {argv}")


def run(runner, folder):
    """The script's own wait is replaced by a no-op: the tests count the reads, they do not sleep."""
    lines = []
    return slc.run(folder, runner, lines.append, nap=lambda: None), lines


def point(lines, number):
    return next(line for line in lines if line.startswith(f"{number} "))


@pytest.mark.parametrize("knobs,fault", [
    ({"clone": False}, "not a git clone"),
    ({"status_code": 1}, "worktree could not be read"),
    ({"dirty": True}, "uncommitted changes"),
    ({"commits": 1}, "the clone already has commits"),
    ({"commits": 40}, "the clone already has commits"),
    ({"commits_code": 1}, "the commits of the clone could not be counted"),
    ({"origin": None}, "no remote named origin"),
    ({"lsremote_code": 1}, "origin could not be read"),
    ({"empty": False}, "origin is not empty"),
    ({"origin": "https://gitlab.example/team/repo.git"}, "not a github.com repository"),
    ({"push_fails": (1,)}, "the contents write did not land"),
    ({"push_fails": (2,)}, "the probe branch did not land"),
    ({"head": "nope"}, "the head commit could not be read"),
    ({"head_code": 1}, "the head commit could not be read"),
    ({"head_code": 1, "head_out": HEAD}, "the head commit could not be read"),
    ({"pr_code": 1}, "the draft pull request was not opened"),
    ({"pr_answer": "{}"}, "had no number"),
    ({"pr_answer": json.dumps({"number": "seven", "head": {"sha": PROBE}})}, "had no number"),
    ({"pr_answer": json.dumps({"number": 7, "head": {"sha": "nope"}})}, "had no head commit"),
], ids=["not-a-clone", "status-fails", "dirty", "one-local-commit", "many-local-commits", "commits-call-fails",
        "no-origin", "ls-remote-fails", "not-empty", "not-github", "main-push-fails", "branch-push-fails",
        "head-not-a-sha", "head-call-fails", "head-fails-with-a-sha", "pr-open-fails", "pr-answer-empty",
        "pr-number-not-an-int", "pr-head-not-a-sha"])
def test_a_refusal_names_its_cause_and_exits_two(tmp_path, knobs, fault):
    code, lines = run(FakeRunner(**knobs), tmp_path)
    assert code == 2 and lines[-1].startswith("refused:"), lines
    assert fault in lines[-1], lines
    assert sum(line.startswith("refused:") for line in lines) == 1  # and nothing is printed after it


def test_a_folder_that_cannot_hold_the_probe_files_is_refused(tmp_path):
    folder = tmp_path / "a-file"
    folder.write_text("x", encoding="utf-8")
    code, lines = run(FakeRunner(), folder)
    assert code == 2 and "probe files" in lines[0]


def test_every_point_passes_and_prints_one_line_each(tmp_path):
    r = FakeRunner()
    code, lines = run(r, tmp_path)
    assert code == 0 and len(lines) == 6, lines
    for number in range(1, 7):
        assert "pass" in point(lines, number), lines[number - 1]
    assert ["git", "-C", str(tmp_path), "push", "-q", "origin", "HEAD:refs/heads/main"] in r.calls
    assert ["git", "-C", str(tmp_path), "push", "-q", "origin", slc.PROBE_BRANCH] in r.calls
    create = next(c for c in r.calls if c[:2] == ["gh", "api"] and c[2] == f"repos/{REPO}/pulls")
    assert "draft=true" in create


def test_the_pull_request_leaves_draft_with_the_gh_command_and_never_a_rest_update(tmp_path):
    """The REST update of a pull request has no draft field and ignores it, so the merge of a draft is refused:
    the ready step is `gh pr ready`, the command the service uses, and no REST update is sent at all."""
    r = FakeRunner()
    code, lines = run(r, tmp_path)
    assert code == 0, lines
    assert ["gh", "pr", "ready", "7", "-R", REPO] in r.calls
    assert not any(c[:2] == ["gh", "api"] and c[2] == f"repos/{REPO}/pulls/7" for c in r.calls)


def test_the_probe_commit_carries_a_trivial_workflow_that_starts_when_the_draft_is_left(tmp_path):
    run(FakeRunner(), tmp_path)
    workflow = (tmp_path / ".github" / "workflows" / "live-check.yml").read_text(encoding="utf-8")
    assert "pull_request" in workflow and "echo" in workflow
    assert "ready_for_review" in workflow  # the checks then prove the ready step, not the opening of the draft
    assert str(tmp_path) not in workflow and (tmp_path / slc.PROBE_FILE).exists()


def test_the_merge_call_names_the_head_commit_and_the_merge_method(tmp_path):
    r = FakeRunner()
    code, _ = run(r, tmp_path)
    assert code == 0
    merge = next(c for c in r.calls if c[:2] == ["gh", "api"] and c[2].endswith("/merge"))
    assert merge[2] == f"repos/{REPO}/pulls/7/merge"
    assert "-X" in merge and "PUT" in merge and f"sha={PROBE}" in merge and "merge_method=merge" in merge
    assert any(c[2].startswith(f"repos/{REPO}/compare/{PROBE}") for c in r.calls)  # main read back


def test_checks_that_never_appear_are_reported_as_one_failed_point(tmp_path):
    r = FakeRunner(checks_after=99)
    code, lines = run(r, tmp_path)
    assert code == 1 and "fail" in point(lines, 3)
    assert "pass" in point(lines, 6)  # the rest still runs
    assert r.reads == slc.ATTEMPTS  # counted work, not a wall clock


def test_checks_that_show_at_once_are_read_only_once(tmp_path):
    r = FakeRunner(checks_after=1)
    code, lines = run(r, tmp_path)
    assert code == 0 and "pass" in point(lines, 3)
    assert r.reads == 1


def test_check_runs_that_are_refused_are_reported_not_readable_and_the_run_goes_on(tmp_path):
    r = FakeRunner(check_runs_code=403)
    code, lines = run(r, tmp_path)
    assert code == 0
    assert "not readable" in point(lines, 5) and "403" in point(lines, 5)
    assert "pass" in point(lines, 3) and "pass" in point(lines, 4) and "pass" in point(lines, 6)


@pytest.mark.parametrize("refusal", [404, 401, 500], ids=["not-found", "unauthenticated", "server-error"])
def test_a_refusal_of_the_check_runs_read_that_is_not_403_fails_the_point(tmp_path, refusal):
    """Only a refused-for-permissions read is the fine-grained token's expected answer: any other code means the
    repository or the call is wrong, and reporting it as a pass would hide that."""
    code, lines = run(FakeRunner(check_runs_code=refusal), tmp_path)
    assert code == 1 and "fail" in point(lines, 5), lines
    assert "pass" in point(lines, 6)  # the rest still runs


def test_reads_that_cannot_be_made_at_all_fail_their_points(tmp_path):
    code, lines = run(FakeRunner(reads_fail=True), tmp_path)
    assert code == 1
    for number in (3, 4, 5):
        assert "fail" in point(lines, number), lines[number - 1]
    assert "pass" in point(lines, 6)


def test_a_read_that_answers_something_unreadable_is_reported(tmp_path):
    code, lines = run(FakeRunner(read_body="not json"), tmp_path)
    assert code == 1
    for number in (3, 4, 5):
        assert "fail" in point(lines, number), lines[number - 1]


def test_a_pull_request_that_cannot_be_marked_ready_is_reported(tmp_path):
    code, lines = run(FakeRunner(ready_code=1), tmp_path)
    assert code == 1 and "could not be marked ready" in point(lines, 3)
    assert "pass" in point(lines, 6)


def test_a_merge_that_is_refused_is_reported_not_raised(tmp_path):
    code, lines = run(FakeRunner(merge_code=1), tmp_path)
    assert code == 1 and "fail" in point(lines, 6)


def test_a_call_that_does_not_finish_stops_the_run_with_one_fixed_line(tmp_path):
    code, lines = run(FakeRunner(hang="rev-parse"), tmp_path)
    assert code == 2 and len(lines) == 1, lines
    assert "did not finish" in lines[0] and str(tmp_path) not in lines[0]


def test_a_call_that_does_not_finish_at_the_end_keeps_the_points_already_printed(tmp_path):
    code, lines = run(FakeRunner(hang="merge"), tmp_path)
    assert code == 2 and len(lines) == 6, lines
    assert all("pass" in line for line in lines[:5]), lines[:5]
    assert "did not finish" in lines[5] and str(tmp_path) not in lines[5]


@pytest.mark.parametrize("knobs", [{"compare_code": 1}, {"compare_code": 1, "compare_out": "ahead"},
                                   {"compare_status": "nonsense"}],
                         ids=["compare-call-fails", "compare-fails-with-a-state", "not-a-compare-state"])
def test_main_that_cannot_be_read_back_fails_the_merge_point(tmp_path, knobs):
    code, lines = run(FakeRunner(**knobs), tmp_path)
    assert code == 1 and "read back" in point(lines, 6)


def test_main_that_does_not_hold_the_commit_fails_the_merge_point(tmp_path):
    code, lines = run(FakeRunner(compare_status="diverged"), tmp_path)
    assert code == 1 and "fail" in point(lines, 6)


@pytest.mark.parametrize("origin", ["https://mygithub.com/acme/scratch.git", "https://evilgithub.com/acme/scratch.git",
                                    "git@notgithub.com:acme/scratch.git"],
                         ids=["host-ends-in-github-com", "host-carries-github-com", "scp-like-lookalike"])
def test_an_origin_whose_host_only_looks_like_github_is_refused(tmp_path, origin):
    code, lines = run(FakeRunner(origin=origin), tmp_path)
    assert code == 2 and "not a github.com repository" in lines[-1], lines


def test_an_origin_of_another_host_whose_path_carries_github_com_is_refused(tmp_path):
    code, lines = run(FakeRunner(origin="https://gitlab.example/github.com/acme/scratch.git"), tmp_path)
    assert code == 2 and "not a github.com repository" in lines[-1], lines


@pytest.mark.parametrize("origin", ["git@github.com:acme/scratch.git", "https://github.com/acme/scratch.git",
                                    "ssh://git@github.com/acme/scratch.git", "https://github.com/acme/scratch"],
                         ids=["scp-like", "https-with-dot-git", "ssh-url", "https-plain"])
def test_a_github_origin_in_any_of_its_forms_is_taken(tmp_path, origin):
    r = FakeRunner(origin=origin)
    code, lines = run(r, tmp_path)
    assert code == 0, lines
    assert any(c[:2] == ["gh", "api"] and c[2].startswith(f"repos/{REPO}/") for c in r.calls)


def test_no_printed_line_carries_a_token_shaped_text_or_the_folder(tmp_path):
    code, lines = run(FakeRunner(merge_code=1, check_runs_code=403), tmp_path)
    assert code == 1 and lines
    for line in lines:
        assert TOKEN_SHAPED not in line
        assert str(tmp_path) not in line


def test_main_needs_exactly_one_folder(capsys):
    assert slc.main([]) == 2
    assert slc.main(["a", "b"]) == 2
    assert "usage" in capsys.readouterr().out
