"""tools/git_runs.py: when git 2.43 runs on main, the one issue of a red run, and the age of the runner's git.

GitHub is faked at the runner boundary: each `gh api` call is answered from a table."""

import json

import pytest

from tools import git_runs

HEAD, OLD, GREEN = "a" * 40, "b" * 40, "c" * 40
REPO = "owner/name"


class GitHub:
    """Answers `gh api` from the runs (newest first), their git 2.43 check and the open issues."""

    def __init__(self, runs=(), issues=(), tags=(), git="git version 2.56.1", broken=""):
        self.runs = [{"id": 100 - n, "event": event, "head_sha": sha, "conclusion": conclusion, "gate": gate}
                     for n, (event, sha, conclusion, gate) in enumerate(runs)]
        self.issues, self.tags, self.git, self.broken = list(issues), tags, git, broken
        self.written, self.calls = [], []

    def __call__(self, argv):
        self.calls.append(argv)
        if argv == ["git", "--version"]:
            return 0, self.git + "\n", ""
        assert argv[:2] == ["gh", "api"]
        args = argv[2:]
        method = "GET"
        if args[0] == "--method":
            method, args = args[1], args[2:]
        url, fields = args[0], dict(a.split("=", 1) for a in args[1:] if a != "-f")
        if self.broken and self.broken in url:
            return 1, "", "HTTP 502"
        if fields:
            self.written.append((method, url, fields))
            return 0, json.dumps({"number": 7}), ""
        if "/matching-refs/" in url:
            return 0, json.dumps([{"ref": f"refs/tags/{t}"} for t in self.tags]), ""
        if "/issues?" in url:
            return 0, json.dumps(self.issues), ""
        if "/jobs?" in url:
            run = next(r for r in self.runs if f"/runs/{r['id']}/" in url)
            jobs = [{"name": "has main moved?", "conclusion": "success"}]
            if run["gate"]:
                jobs.append({"name": "git matrix (2.43)", "conclusion": run["gate"]})
            return 0, json.dumps({"jobs": jobs}), ""
        event = url.split("event=")[1].split("&")[0]
        return 0, json.dumps({"workflow_runs": [r for r in self.runs if r["event"] == event]}), ""


def asked(github, force="false", head=HEAD, run_id="999"):
    run, since, _ = git_runs.moved({"HEAD_SHA": head, "REPO": REPO, "RUN_ID": run_id, "FORCE": force}, github)
    return run, since


def ran(sha, gate, event="schedule", conclusion=None):
    return event, sha, conclusion or ("success" if gate != "failure" else "failure"), gate


@pytest.mark.parametrize(("runs", "expected"), [
    pytest.param([], (True, ""), id="the first run"),
    pytest.param([ran(OLD, "success")], (True, OLD), id="main moved"),
    pytest.param([ran(HEAD, "success")], (False, HEAD), id="main has not moved"),
    pytest.param([ran(HEAD, "failure"), ran(GREEN, "success")], (False, GREEN), id="a red commit is not run again"),
    pytest.param([ran(OLD, "failure"), ran(GREEN, "success")], (True, GREEN), id="the range starts at the last green"),
    pytest.param([ran(HEAD, "skipped"), ran(OLD, None), ran(GREEN, "success")], (True, GREEN),
                 id="a run that tested nothing does not count"),
    pytest.param([ran(HEAD, "failure", conclusion="cancelled"), ran(GREEN, "success")], (True, GREEN),
                 id="a cancelled run does not count"),
    pytest.param([ran(HEAD, "success", "workflow_dispatch")], (False, HEAD), id="a run by hand counts"),
    pytest.param([ran(HEAD, "success", "push")], (True, ""), id="a push is no git 2.43 run"),
])
def test_git_2_43_runs_when_main_moved_since_its_last_run(runs, expected):
    assert asked(GitHub(runs)) == expected


def test_the_run_that_asks_is_not_its_own_history():
    assert asked(GitHub([ran(HEAD, "success")]), run_id="100") == (True, "")


def test_a_run_by_hand_runs_without_a_move():
    assert asked(GitHub([ran(HEAD, "success")]), force="true") == (True, HEAD)


@pytest.mark.parametrize("broken", ["/workflows/", "/jobs?"])
def test_an_unanswered_question_runs_the_suite(broken):
    assert asked(GitHub([ran(HEAD, "success")], broken=broken)) == (True, "")


BAD_INPUT = [("HEAD_SHA", ""), ("HEAD_SHA", "main"), ("REPO", ""), ("REPO", "owner/name/../other")]


@pytest.mark.parametrize(("name", "value"), BAD_INPUT)
def test_a_bad_commit_or_repo_is_not_asked_about_and_the_suite_runs(name, value):
    github = GitHub([ran(OLD, "success")])
    run, since, say = git_runs.moved({"HEAD_SHA": HEAD, "REPO": REPO, name: value}, github)
    assert (run, since, github.calls) == (True, "", [])
    assert "HEAD_SHA or REPO is not valid" in say


def part(tmp_path, number, failed):
    path = tmp_path / f"part-{number}.json"
    path.write_text(json.dumps({"failed": failed}))
    return str(path)


def env(**changes):
    return {"HEAD_SHA": HEAD, "SINCE": GREEN, "REPO": REPO, "RUN_URL": "https://example.invalid/run", **changes}


def test_a_red_run_opens_an_issue_with_the_failing_tests_and_the_commit_range(tmp_path):
    github = GitHub()
    reports = [part(tmp_path, 1, ["tests/test_b.py::test_two"]), part(tmp_path, 2, ["tests/test_a.py::test_one[@x`]"])]

    git_runs.report(env(), reports, github)

    [(method, url, fields)] = github.written
    assert (method, url) == ("GET", f"repos/{REPO}/issues")  # `gh api` posts when a field is given
    assert fields["title"] == "git 2.43: the test suite fails on main"
    assert f"https://github.com/{REPO}/compare/{GREEN}...{HEAD}" in fields["body"]
    # in a code block, so a test id mentions no one
    assert "```\ntests/test_a.py::test_one[@x']\ntests/test_b.py::test_two\n```" in fields["body"]


OURS = {"number": 7, "title": "git 2.43: the test suite fails on main", "user": {"login": "github-actions[bot]"}}


@pytest.mark.parametrize(("other", "updated"), [
    ({}, True), ({"title": "another red thing"}, False), ({"user": {"login": "someone"}}, False),
    ({"pull_request": {}}, False)], ids=["the open one", "another title", "another author", "a pull request"])
def test_a_second_red_run_rewrites_the_open_issue_instead_of_opening_another(tmp_path, other, updated):
    github = GitHub(issues=[{**OURS, **other}])

    git_runs.report(env(), [part(tmp_path, 1, ["tests/test_a.py::test_one"])], github)

    [(method, url, _)] = github.written
    assert (method, url) == (("PATCH", f"repos/{REPO}/issues/7") if updated else ("GET", f"repos/{REPO}/issues"))


@pytest.mark.parametrize(("name", "value"), BAD_INPUT)
def test_a_bad_commit_or_repo_reports_nothing(name, value):
    github = GitHub()
    with pytest.raises(ValueError, match="HEAD_SHA or REPO is not valid"):
        git_runs.report(env(**{name: value}), [], github)
    assert github.calls == []


def test_when_the_open_issues_cannot_be_read_no_second_one_is_opened(tmp_path):
    github = GitHub(broken="/issues?")
    with pytest.raises(ValueError, match="gh api failed"):
        git_runs.report(env(), [part(tmp_path, 1, [])], github)
    assert github.written == []


@pytest.mark.parametrize("since", ["", HEAD], ids=["no green run", "the same commit passed before"])
def test_without_an_earlier_green_commit_the_range_is_said_to_be_unknown(since):
    body = git_runs.issue_body(env(SINCE=since), [])
    assert "Commit range: unknown" in body and "compare" not in body
    assert "name no failing test" in body


def test_a_long_list_of_failures_is_cut(tmp_path):
    body = git_runs.issue_body(env(), [f"t::{n:03}" for n in range(205)])
    assert "t::199" in body and "t::200" not in body and "and 5 more" in body


def test_a_missing_or_broken_part_report_does_not_stop_the_others(tmp_path):
    (tmp_path / "bad.json").write_text("not json")
    paths = [str(tmp_path / "bad.json"), str(tmp_path / "none.json"), part(tmp_path, 1, ["t::one"])]
    assert git_runs.failed_tests(paths) == ["t::one"]


TAGS = ("v2.55.1", "v2.56.1", "v2.57.0-rc1", "v2.9.5", "junk")


@pytest.mark.parametrize(("git", "tags", "broken", "warns", "says"), [
    ("git version 2.56.1", TAGS, "", False, "runner's git 2.56.1. Latest stable git: 2.56.1."),
    ("git version 2.57.0", TAGS, "", False, "Latest stable git: 2.56.1."),
    ("git version 2.55.1", TAGS, "", True, "older, so git 2.56.1 is not tested"),
    ("git version 2.56.1", TAGS, "matching-refs", True, "Latest stable git: unknown. The two could not be compared."),
    ("nonsense", TAGS, "", True, "runner's git unknown"),
], ids=["up to date", "newer", "older", "no answer", "no version"])
def test_an_older_runner_git_than_the_latest_stable_is_said_aloud(git, tags, broken, warns, says):
    said, warn = git_runs.latest(GitHub(tags=tags, git=git, broken=broken))
    assert warn is warns and says in said
    assert said.startswith("git matrix (latest): the suite was not run here.")


def test_the_commands_write_the_outputs_the_jobs_read(tmp_path, monkeypatch, capsys):
    out, summary = tmp_path / "out", tmp_path / "summary"
    for name, value in {"GITHUB_OUTPUT": out, "GITHUB_STEP_SUMMARY": summary, "HEAD_SHA": HEAD, "REPO": REPO,
                        "RUN_ID": "1", "FORCE": "false"}.items():
        monkeypatch.setenv(name, str(value))

    assert git_runs.main(["moved"], GitHub([ran(OLD, "success")])) == 0
    assert git_runs.main(["latest"], GitHub(tags=["v2.99.0"])) == 0

    assert out.read_text() == f"run=true\nsince={OLD}\n"
    assert "not tested" in summary.read_text()
    assert "::warning title=git version::" in capsys.readouterr().out
    assert git_runs.main(["else"], GitHub()) == 2
