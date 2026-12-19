"""Posting a review round to a GitHub pull request. A fake runner stands in for `gh`: no network, no gh."""

import json
import subprocess

import pytest

from moshpit.integrations import forge
from tests.forge_helpers import scoped_github


class Fail:
    """A scripted gh failure: exit code 1 with this stderr. `times`: how often, then the next answer applies."""

    def __init__(self, stderr, times=1):
        self.stderr, self.times = stderr, times


PATCH = "@@ -10,3 +10,4 @@ def f():\n a\n+b\n c\n d\n"  # new lines 10..13
FILES = [{"filename": "src/a.py", "patch": PATCH}]


def posts(gh):
    return [json.loads(stdin) for argv, stdin in gh.calls if "--method" in argv and argv[2].endswith("/reviews")]


class FakeGh:
    """Records every gh call and answers from a script keyed by a word in the argv or stdin."""

    def __init__(self, answers=None):
        self.calls: list[tuple[list[str], str | None]] = []
        self.answers = answers or {}

    def __call__(self, argv, stdin=None, cwd=None, env=None):
        self.calls.append((list(argv), stdin))
        for key, out in self.answers.items():
            if key in " ".join(argv) or (stdin and key in stdin):
                if isinstance(out, Fail):
                    if out.times > 0:
                        out.times -= 1
                        return subprocess.CompletedProcess(argv, 1, "", out.stderr)
                    continue
                return subprocess.CompletedProcess(argv, 0, out if isinstance(out, str) else json.dumps(out), "")
        return subprocess.CompletedProcess(argv, 0, "{}", "")


REVIEW = {"verdict": "changes", "summary": "Two things to fix.", "findings": [
    {"severity": "blocking", "file": "src/a.py", "line": 12, "text": "Off by one."},
    {"severity": "advisory", "file": None, "line": None, "text": "Consider a shorter name."}]}


def test_body_has_verdict_summary_and_general_findings():
    body = forge.review_body(REVIEW)
    assert body.startswith("Verdict: changes requested")
    assert "Two things to fix." in body
    assert "Consider a shorter name." in body  # no file and line: it lives in the body
    assert "Off by one." not in body  # it is an inline comment


def test_should_fix_review_reads_changes_requested_and_labelled():
    review = {"verdict": "changes", "summary": "One fix.", "findings": [
        {"severity": "should-fix", "file": "src/a.py", "line": 3, "text": "Add a test."},
        {"severity": "nit", "file": None, "line": None, "text": "Rename it."}]}
    assert forge.review_body(review).startswith("Verdict: changes requested")
    assert "**Nit.** Rename it." in forge.review_body(review)
    inline, _ = forge.split_findings(review)
    assert inline[0]["body"].startswith("**Should-fix.**")


def test_approve_verdict_wording():
    assert forge.review_body({"verdict": "approve", "summary": "ok", "findings": []}).startswith("Verdict: approved")


def test_inline_comments_only_for_findings_with_file_and_line():
    cs = forge.inline_comments(REVIEW)
    assert cs == [{"index": 0, "path": "src/a.py", "line": 12, "side": "RIGHT", "body": "**Blocking.** Off by one."}]


def test_text_is_scrubbed_of_attribution_and_home_paths():
    r = {"verdict": "approve", "summary": "Looks fine. Generated with Claude Code\n/home/zed/secret/x.py",
         "findings": [{"severity": "advisory", "file": "a.py", "line": 1, "text": "Co-Authored-By: Claude <n@a.com>\nreal"}]}
    out = forge.review_body(r) + forge.inline_comments(r)[0]["body"]
    assert "Claude" not in out and "Generated with" not in out
    assert "real" in out and "/home/zed" not in out


def test_save_review_writes_file_and_post_reads_it_back(tmp_path):
    p = forge.save_review(tmp_path, "proj", "T-1", "uid1", REVIEW)
    assert p == tmp_path / "reviews" / "proj" / "T-1" / "uid1.json"
    assert forge.load_review(p) == REVIEW


def test_github_event_is_always_comment_and_comment_ids_come_back():
    gh = FakeGh({"/reviews/77/comments": [{"id": 501, "path": "src/a.py", "line": 12}],
                 "pulls/5/files": FILES, "pulls/5/reviews": {"id": 77}})
    posted = scoped_github(gh, cwd="/repo").post_review(5, REVIEW)
    payload = posts(gh)[0]
    assert payload["event"] == "COMMENT"
    assert payload["comments"] == [{"path": "src/a.py", "line": 12, "side": "RIGHT", "body": "**Blocking.** Off by one."}]
    assert payload["body"].startswith("Verdict: changes requested")
    assert posted == {"review_id": 77, "comments": {0: 501}}
    assert any(argv[:3] == ["gh", "api", "repos/acme/repo/pulls/5/reviews"] for argv, _ in gh.calls)


def test_find_pr_by_branch_and_none_when_absent():
    assert scoped_github(FakeGh({"pr list": [{"number": 9}]})).find_pr("feat") == 9
    assert scoped_github(FakeGh({"pr list": []})).find_pr("feat") is None


def test_reply_posts_to_the_comment_thread():
    gh = FakeGh()
    scoped_github(gh).reply(5, 501, "Fixed in abc123.")
    argv, stdin = gh.calls[0]
    assert "repos/acme/repo/pulls/5/comments/501/replies" in argv
    assert json.loads(stdin or "") == {"body": "Fixed in abc123."}


def test_resolve_threads_resolves_only_open_threads_of_given_comments():
    threads = {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [
        {"id": "T1", "isResolved": False, "comments": {"nodes": [{"databaseId": 501}]}},
        {"id": "T2", "isResolved": False, "comments": {"nodes": [{"databaseId": 999}]}},
        {"id": "T3", "isResolved": True, "comments": {"nodes": [{"databaseId": 502}]}}]}}}}}
    gh = FakeGh({"reviewThreads(": threads})
    assert scoped_github(gh).resolve_threads(5, [501, 502]) == 1
    mutations = [c for c in gh.calls if "resolveReviewThread" in " ".join(c[0])]
    assert len(mutations) == 1 and "T1" in " ".join(mutations[0][0])


def test_the_forge_is_chosen_by_the_kind_of_the_forge_section():
    from moshpit.integrations import forge_config, gitlab
    c = forge_config.ForgeConfig("github", "github.com", "t", "org/repo", "O", "2026-12-18", None)
    assert isinstance(forge.for_config(c, FakeGh(), token="x", data_dir=None), forge.GitHub)
    c = forge_config.ForgeConfig("gitlab", "git.corp.example", "t", "org/repo", "O", "2026-12-18", None)
    assert isinstance(forge.for_config(c, FakeGh(), token="x", data_dir=None), gitlab.GitLab)


def test_runner_failure_raises_forge_error():
    def boom(argv, stdin=None, cwd=None, env=None):
        return subprocess.CompletedProcess(argv, 1, "", "HTTP 422")
    with pytest.raises(forge.ForgeError, match="422"):
        scoped_github(boom).find_pr("x")


# the review comes back as changes: each fix below has its own test -------------------------------------------------

def test_finding_outside_the_diff_goes_in_the_body_and_the_round_is_posted():
    review = {"verdict": "changes", "summary": "s", "findings": [
        {"severity": "blocking", "file": "src/a.py", "line": 12, "text": "In the diff."},
        {"severity": "blocking", "file": "src/a.py", "line": 99, "text": "Not in the diff."},
        {"severity": "advisory", "file": "src/other.py", "line": 1, "text": "File not in the PR."}]}
    gh = FakeGh({"/reviews/77/comments": [{"id": 501, "path": "src/a.py", "line": 12}],
                 "pulls/5/files": FILES, "pulls/5/reviews": {"id": 77}})
    posted = scoped_github(gh, cwd="/repo").post_review(5, review)
    payload = posts(gh)[0]
    assert [c["line"] for c in payload["comments"]] == [12]
    assert "Not in the diff." in payload["body"] and "`src/a.py:99`" in payload["body"]
    assert "File not in the PR." in payload["body"]
    assert posted["comments"] == {0: 501}


def test_a_422_posts_again_with_every_finding_in_the_body():
    gh = FakeGh({"/reviews/77/comments": [], "pulls/5/files": Fail("HTTP 500"),  # no diff known
                 "pulls/5/reviews": Fail("HTTP 422 line must be part of the diff", times=1),
                 "--input": {"id": 77}})  # the second post goes through
    posted = scoped_github(gh, cwd="/repo").post_review(5, REVIEW)
    first, second = posts(gh)[0], posts(gh)[1]
    assert first["comments"] and second["comments"] == []
    assert "Off by one." in second["body"] and posted["review_id"] == 77


def test_other_errors_are_not_retried():
    gh = FakeGh({"pulls/5/files": FILES, "pulls/5/reviews": Fail("HTTP 403", times=5)})
    with pytest.raises(forge.ForgeError, match="403"):
        scoped_github(gh, cwd="/repo").post_review(5, REVIEW)
    assert len(posts(gh)) == 1


def test_diff_lines_reads_hunks():
    d = forge.diff_lines([{"filename": "x.py", "patch": "@@ -1,2 +5,3 @@\n a\n-b\n+c\n+d\n"}, {"filename": "bin"}])
    assert d == {"x.py": {5, 6, 7}, "bin": set()}


def test_home_paths_of_any_user_and_system_are_scrubbed_but_not_mnt_home():
    out = forge.clean("see /home/zed/p/x.py, /Users/amy/p/y.py and C:\\Users\\bob\\p\\z.py; /mnt/home/x/keep.py")
    assert "zed" not in out and "amy" not in out and "bob" not in out
    assert "/mnt/home/x/keep.py" in out


def test_inline_paths_are_repo_relative_or_the_finding_moves_to_the_body():
    review = {"verdict": "changes", "summary": "s", "findings": [
        {"severity": "blocking", "file": "/repo/src/a.py", "line": 12, "text": "absolute inside the repo"},
        {"severity": "blocking", "file": "/home/zed/else/b.py", "line": 3, "text": "absolute outside"},
        {"severity": "blocking", "file": "C:\\Users\\bob\\c.py", "line": 3, "text": "windows"},
        {"severity": "blocking", "file": "../x.py", "line": 3, "text": "dotdot"},
        {"severity": "blocking", "file": "./src/a.py", "line": 13, "text": "dot slash"}]}
    inline, rest = forge.split_findings(review, "/repo")
    assert [(c["path"], c["line"]) for c in inline] == [("src/a.py", 12), ("src/a.py", 13)]
    body = forge.review_body(review, rest, "/repo")
    assert "absolute outside" in body and "windows" in body and "dotdot" in body
    assert "zed" not in body and "bob" not in body and "/home/" not in body


def test_error_text_does_not_carry_paths():
    def boom(argv, stdin=None, cwd=None, env=None):
        return subprocess.CompletedProcess(argv, 1, "", "bad path /home/zed/x/a.py")
    with pytest.raises(forge.ForgeError) as e:
        scoped_github(boom).find_pr("x")
    assert "zed" not in str(e.value)


def test_comment_listing_is_paged_and_threads_are_paged():
    many = [[{"id": i, "path": "src/a.py", "line": 12} for i in (1,)], [{"id": 2, "path": "src/a.py", "line": 12}]]
    review = {"verdict": "changes", "summary": "s", "findings": [
        {"severity": "blocking", "file": "src/a.py", "line": 12, "text": "one"},
        {"severity": "blocking", "file": "src/a.py", "line": 12, "text": "two"}]}
    gh = FakeGh({"/reviews/77/comments": many, "pulls/5/files": FILES, "pulls/5/reviews": {"id": 77}})
    assert scoped_github(gh, cwd="/repo").post_review(5, review)["comments"] == {0: 1, 1: 2}
    assert any("--paginate" in argv and "--slurp" in argv for argv, _ in gh.calls)

    def page(nodes, nxt):
        return {"data": {"repository": {"pullRequest": {"reviewThreads": {
            "pageInfo": {"hasNextPage": bool(nxt), "endCursor": nxt}, "nodes": nodes}}}}}
    t1 = [{"id": "T1", "isResolved": False, "comments": {"nodes": [{"databaseId": 1}]}}]
    t2 = [{"id": "T2", "isResolved": False, "comments": {"nodes": [{"databaseId": 2}]}}]
    calls = []

    def runner(argv, stdin=None, cwd=None, env=None):
        calls.append(argv)
        if "reviewThreads" in " ".join(argv):
            return subprocess.CompletedProcess(argv, 0, json.dumps(page(t2, None) if "after=C1" in argv else page(t1, "C1")), "")
        return subprocess.CompletedProcess(argv, 0, "{}", "")
    assert scoped_github(runner).resolve_threads(5, [1, 2]) == 2


def test_listing_failure_after_the_post_still_returns_the_posted_review():
    gh = FakeGh({"/reviews/77/comments": Fail("HTTP 502", times=9), "pulls/5/files": FILES,
                 "pulls/5/reviews": {"id": 77}})
    posted = scoped_github(gh, cwd="/repo").post_review(5, REVIEW)
    assert posted["review_id"] == 77 and posted["comments"] == {} and posted["unknown_comments"] is True


# second review round ---------------------------------------------------------------------------------------------

def test_home_path_scrub_ignores_the_case_of_the_user_name():
    out = forge.clean("see /home/Marek/p/x.py and /home/ZED/q.py")
    assert "Marek" not in out and "ZED" not in out and "~/p/x.py" in out


def test_thread_cursor_is_sent_as_a_string_field():
    seen = []

    def runner(argv, stdin=None, cwd=None, env=None):
        seen.append(argv)
        nxt = None if any(a.startswith("after=") for a in argv) else "123"  # a cursor that looks like a number
        return subprocess.CompletedProcess(argv, 0, json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": {
            "pageInfo": {"hasNextPage": bool(nxt), "endCursor": nxt}, "nodes": []}}}}}), "")
    scoped_github(runner).resolve_threads(5, [1])
    second = seen[1]
    assert second[second.index("after=123") - 1] == "-f"


def test_body_keeps_the_file_name_when_the_path_is_not_in_the_repo():
    review = {"verdict": "changes", "summary": "s", "findings": [
        {"severity": "blocking", "file": "/home/zed/else/b.py", "line": 3, "text": "outside"},
        {"severity": "blocking", "file": "C:\\Users\\bob\\proj\\c.py", "line": 4, "text": "windows"}]}
    body = forge.review_body(review, root="/repo")
    assert "`b.py:3`" in body and "`c.py:4`" in body
    assert "zed" not in body and "bob" not in body


def test_list_on_empty_output_gives_no_items():
    def runner(argv, stdin=None, cwd=None, env=None):
        return subprocess.CompletedProcess(argv, 0, "", "")
    gh = scoped_github(runner, cwd="/repo")
    assert gh._list("repos/{owner}/{repo}/pulls/5/files") == []
    assert forge.diff_lines(gh._list("x")) == {}
