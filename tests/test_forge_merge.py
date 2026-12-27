"""What moshpit reads on GitHub before it merges a pull request, and the merge call. `gh` is fake: no network. An answer
that is not whole or not understood is never a good one."""

import json
import subprocess

import pytest

from moshpit.integrations import forge, forge_merge
from tests.forge_helpers import SCOPE

SHA = "a" * 40
MERGED = "b" * 40
PULL = {"state": "open", "draft": False, "merged": False, "merge_commit_sha": None, "head": {"sha": SHA},
        "base": {"ref": "main"}}


class Gh:
    """Answers by the end of the endpoint (without the query); a str is stderr of a failed call."""

    def __init__(self, **answers):
        self.answers, self.calls = answers, []

    def __call__(self, argv, stdin=None, cwd=None, env=None):
        self.calls.append((list(argv), stdin))
        end = argv[2].split("?")[0].rsplit("/", 1)[-1].replace("-", "_")
        out = self.answers["pull" if end.isdigit() else end]
        if isinstance(out, str):
            return subprocess.CompletedProcess(argv, 1, "", out)
        return subprocess.CompletedProcess(argv, 0, json.dumps(out), "")


def on(gh) -> forge_merge.GitHubMerge:
    return forge_merge.GitHubMerge("acme/repo", "FAKE-forge-token", gh, SCOPE["data_dir"])


def pages(key, *items, total=None):
    items = [{"id": i, **x} if isinstance(x, dict) else x for i, x in enumerate(items)]
    return [{"total_count": len(items) if total is None else total, key: list(items)}]


def status(state, context="ci"):
    return {"context": context, "state": state}


def run(state="completed", conclusion="success", name="test"):
    return {"name": name, "status": state, "conclusion": conclusion}


def suite(state, runs, conclusion=None, app="ci-app"):
    return {"status": state, "conclusion": conclusion, "latest_check_runs_count": runs, "app": {"slug": app}}


def checks(statuses=(), runs=(), suites=()):
    return Gh(status=pages("statuses", *statuses), check_runs=pages("check_runs", *runs),
              check_suites=pages("check_suites", *suites))


# ---------------------------------------------------------------- the pull request and its reviews


def test_the_pull_request_as_it_is_now():
    trial = {**PULL, "merge_commit_sha": MERGED}  # GitHub names a trial commit before the merge
    assert on(Gh(pull=trial)).pull(7) == forge_merge.Pull("open", False, False, "main", SHA, None)
    done = {**PULL, "state": "closed", "merged": True, "merge_commit_sha": MERGED}
    assert on(Gh(pull=done)).pull(7) == forge_merge.Pull("closed", False, True, "main", SHA, MERGED)


BROKEN_PULL = {
    "nothing": {}, "a list": [], "no head": {**PULL, "head": None}, "a head that is no commit": {**PULL, "head": {"sha": "x"}},
    "no base": {**PULL, "base": {}}, "draft not said": {**PULL, "draft": None}, "merged not said": {**PULL, "merged": None},
    "another state": {**PULL, "state": "locked"}, "merged without its commit": {**PULL, "merged": True},
}


@pytest.mark.parametrize("answer", BROKEN_PULL.values(), ids=BROKEN_PULL)
def test_half_an_answer_about_the_pull_request_is_an_error(answer):
    with pytest.raises(forge.ForgeError):
        on(Gh(pull=answer)).pull(7)


def test_every_page_of_the_reviews():
    one = {"id": 1, "commit_id": SHA, "state": "COMMENTED", "body": "first"}
    two = {"id": 2, "commit_id": MERGED, "state": "DISMISSED", "body": None}
    assert on(Gh(reviews=[[one], [two]])).reviews(7) == [forge_merge.Review(1, SHA, "COMMENTED", "first"),
                                                         forge_merge.Review(2, MERGED, "DISMISSED", "")]


@pytest.mark.parametrize("answer", [{}, [{}], [[{"id": "1", "state": "COMMENTED"}]], [[{"id": 1}]]])
def test_reviews_that_cannot_be_read_are_no_empty_list(answer):
    with pytest.raises(forge.ForgeError):
        on(Gh(reviews=answer)).reviews(7)


# ---------------------------------------------------------------- the checks of one commit


OUTCOMES = {
    "status success": (status("success"), None, "ok"),
    "status pending": (status("pending"), None, "running"),
    "status failure": (status("failure"), None, "failed"),
    "status error": (status("error"), None, "failed"),
    "status of a new kind": (status("paused"), None, "unknown"),
    "success": (None, run(), "ok"),
    "skipped": (None, run(conclusion="skipped"), "ok"),
    "neutral": (None, run(conclusion="neutral"), "ok"),
    **{s: (None, run(s, None), "running") for s in ("queued", "in_progress", "waiting", "requested", "pending")},
    **{c: (None, run(conclusion=c), "failed") for c in ("failure", "cancelled", "timed_out", "action_required",
                                                         "startup_failure")},
    "stale": (None, run(conclusion="stale"), "unknown"),
    "completed without a result": (None, run(conclusion=None), "unknown"),
    "a status of a new kind": (None, run("paused", None), "unknown"),
}


@pytest.mark.parametrize(("one_status", "one_run", "outcome"), OUTCOMES.values(), ids=OUTCOMES)
def test_what_a_check_says(one_status, one_run, outcome):
    got = on(checks([one_status] if one_status else [], [one_run] if one_run else [])).checks(SHA)
    assert got.entries == [("ci" if one_status else "test", outcome)]


def test_statuses_and_check_runs_together_and_every_page():
    gh = checks()
    gh.answers["check_runs"] = [{"total_count": 2, "check_runs": [{"id": 1, **run(name="a")}]},
                                {"total_count": 2, "check_runs": [{"id": 2, **run(name="b")}]}]
    gh.answers["status"] = pages("statuses", status("success"))
    assert [n for n, _ in on(gh).checks(SHA).entries] == ["ci", "a", "b"]
    assert all("--paginate" in argv and "--slurp" in argv and SHA in argv[2] for argv, _ in gh.calls)


def test_an_empty_list_is_said_as_it_is():
    assert on(checks()).checks(SHA) == forge_merge.Checks([], False)


SUITES = {"none": ([], False), "one that ran": ([suite("completed", 2)], False), "one still running": ([suite("queued", 1)], True),
          "one without runs": ([suite("queued", 0)], False)}


@pytest.mark.parametrize(("suites", "running"), SUITES.values(), ids=SUITES)
def test_a_suite_with_runs_that_is_not_done_is_running(suites, running):
    assert on(checks(suites=suites)).checks(SHA).suites_running is running


FAILED_WITHOUT_RUNS = {"startup_failure": "failed", "failure": "failed", "action_required": "failed",
                       "cancelled": "failed", None: "unknown", "stale": "unknown", "a new one": "unknown"}


@pytest.mark.parametrize(("conclusion", "outcome"), FAILED_WITHOUT_RUNS.items(), ids=map(str, FAILED_WITHOUT_RUNS))
def test_a_suite_that_ended_badly_without_a_run_is_a_check(conclusion, outcome):
    """A workflow that could not start has a suite and no check run."""
    got = on(checks(runs=[run()], suites=[suite("completed", 0, conclusion)])).checks(SHA)
    assert got.entries == [("test", "ok"), ("ci-app", outcome)]


@pytest.mark.parametrize("conclusion", ["success", "neutral", "skipped"])
def test_a_suite_that_ended_well_adds_nothing(conclusion):
    assert on(checks(runs=[run()], suites=[suite("completed", 0, conclusion)])).checks(SHA).entries == [("test", "ok")]


def test_a_suite_without_runs_that_has_not_ended_adds_nothing():
    assert on(checks(suites=[suite("queued", 0)])).checks(SHA).entries == []


def test_a_failed_suite_with_runs_is_told_by_its_runs():
    assert on(checks(runs=[run()], suites=[suite("completed", 1, "failure")])).checks(SHA).entries == [("test", "ok")]


@pytest.mark.parametrize("app", [None, "ci", {}, {"slug": 7}])
def test_a_suite_without_an_app_name_still_counts(app):
    broken = {**suite("completed", 0, "startup_failure"), "app": app}
    assert on(checks(suites=[broken])).checks(SHA).entries == [("check suite", "failed")]


@pytest.mark.parametrize("code", ["403", "404"])
def test_suites_that_the_token_may_not_read_are_said_to_be_unknown(code):
    gh = checks()
    gh.answers["check_suites"] = f"gh: no (HTTP {code})"
    assert on(gh).checks(SHA).suites_running is None


UNREADABLE = {
    "no access to check runs": ("check_runs", "gh: no (HTTP 403)"),
    "no access to statuses": ("status", "gh: no (HTTP 403)"),
    "suites: a server error": ("check_suites", "gh: no (HTTP 502)"),
    "a page is missing": ("check_runs", pages("check_runs", run(), total=2)),
    "no total": ("status", [{"statuses": []}]),
    "no list": ("status", [{"total_count": 0}]),
    "no page": ("status", []),
    "no pages": ("status", {"total_count": 0, "statuses": []}),
    "a check without a name": ("check_runs", pages("check_runs", {"status": "completed", "conclusion": "success"})),
    "one item twice hides another": ("check_runs", [{"total_count": 2, "check_runs": [{"id": 1, **run()}]}] * 2),
    "an item without an id": ("check_runs", [{"total_count": 1, "check_runs": [run()]}]),
    "the later page says fewer": ("check_runs", [{"total_count": 2, "check_runs": [{"id": 1, **run()}]},
                                                 {"total_count": 1, "check_runs": []}]),
    "a status without a state": ("status", pages("statuses", {"context": "ci"})),
    "an entry that is no object": ("check_runs", pages("check_runs", "x")),
    "a suite without a count": ("check_suites", pages("check_suites", {"status": "queued"})),
}


@pytest.mark.parametrize(("part", "answer"), UNREADABLE.values(), ids=UNREADABLE)
def test_checks_that_cannot_be_read_whole_are_an_error(part, answer):
    gh = checks([status("success")], [run()])
    gh.answers[part] = answer
    with pytest.raises(forge.ForgeError):
        on(gh).checks(SHA)


# ---------------------------------------------------------------- the merge call


def test_the_commit_a_branch_is_at():
    gh = Gh(main={"ref": "refs/heads/main", "object": {"sha": SHA}})
    assert on(gh).branch_head("main") == SHA


@pytest.mark.parametrize("answer", [{}, [], {"ref": "refs/heads/main"}, {"ref": "refs/heads/main", "object": {"sha": "x"}},
                                    {"ref": "refs/heads/main-2", "object": {"sha": SHA}}])
def test_half_an_answer_about_a_branch_is_an_error(answer):
    with pytest.raises(forge.ForgeError):
        on(Gh(main=answer)).branch_head("main")


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired(["gh"], 1), FileNotFoundError("gh")], ids=["slow", "no gh"])
def test_a_call_without_an_answer_is_a_forge_error_without_a_status(error):
    def gh(argv, **kw):
        raise error

    with pytest.raises(forge.ForgeError) as e:
        on(gh).merge(7, SHA)
    assert e.value.status is None and f"did not answer: {type(error).__name__}" in str(e.value)


def test_the_merge_names_one_commit_and_is_a_merge_commit():
    gh = Gh(merge={"merged": True, "sha": MERGED})
    assert on(gh).merge(7, SHA) == MERGED
    [(argv, stdin)] = gh.calls
    assert argv[1:5] == ["api", "repos/acme/repo/pulls/7/merge", "--method", "PUT"]
    assert json.loads(stdin) == {"sha": SHA, "merge_method": "merge"}


@pytest.mark.parametrize(("number", "sha"), [(7, "main"), (7, ""), (7, SHA[:12]), (7, SHA + "\n"), (0, SHA), ("7/x", SHA),
                                              (True, SHA)])
def test_nothing_is_called_without_a_number_and_a_full_commit(number, sha):
    gh = Gh()
    with pytest.raises(forge.ForgeError):
        on(gh).merge(number, sha)
    if number != 7:
        for read in (on(gh).pull, on(gh).reviews):
            with pytest.raises(forge.ForgeError):
                read(number)
    else:
        with pytest.raises(forge.ForgeError):
            on(gh).checks(sha)
    assert gh.calls == []


@pytest.mark.parametrize("answer", [{}, {"merged": False, "sha": MERGED}, {"merged": True}, {"merged": True, "sha": "x"}])
def test_an_answer_that_does_not_say_merged_is_an_error(answer):
    with pytest.raises(forge.ForgeError):
        on(Gh(merge=answer)).merge(7, SHA)


def test_a_rate_limit_on_the_suites_is_no_missing_right():
    gh = checks()
    gh.answers["check_suites"] = "gh: API rate limit exceeded (HTTP 403)"
    with pytest.raises(forge.ForgeError):
        on(gh).checks(SHA)


def test_a_real_looking_commit_is_sent_unchanged():
    sha = "1ddc15964f0a9b3e7c2d8a1b5e6f7a8b9c0d1e2f"
    gh = Gh(merge={"merged": True, "sha": MERGED})
    on(gh).merge(7, sha)
    assert json.loads(gh.calls[0][1])["sha"] == sha


@pytest.mark.parametrize("code", [405, 409])
def test_a_refusal_keeps_its_status(code):
    with pytest.raises(forge.ForgeError) as e:
        on(Gh(merge=f"gh: no (HTTP {code})")).merge(7, SHA)
    assert e.value.status == code
