"""Posting a review round to a GitHub pull request. A fake runner stands in for `gh`: no network, no gh."""

import json
import subprocess

import pytest

from moshpit.integrations import forge


class FakeGh:
    """Records every gh call and answers from a script keyed by a word in the argv or stdin."""

    def __init__(self, answers=None):
        self.calls: list[tuple[list[str], str | None]] = []
        self.answers = answers or {}

    def __call__(self, argv, stdin=None, cwd=None):
        self.calls.append((list(argv), stdin))
        for key, out in self.answers.items():
            if key in " ".join(argv) or (stdin and key in stdin):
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
                 "pulls/5/reviews": {"id": 77}})
    posted = forge.GitHub(gh, cwd="/repo").post_review(5, REVIEW)
    payload = json.loads(gh.calls[0][1])
    assert payload["event"] == "COMMENT"
    assert payload["comments"] == [{"path": "src/a.py", "line": 12, "side": "RIGHT", "body": "**Blocking.** Off by one."}]
    assert payload["body"].startswith("Verdict: changes requested")
    assert posted == {"review_id": 77, "comments": {0: 501}}
    assert gh.calls[0][0][:3] == ["gh", "api", "repos/{owner}/{repo}/pulls/5/reviews"]


def test_find_pr_by_branch_and_none_when_absent():
    assert forge.GitHub(FakeGh({"pr list": [{"number": 9}]})).find_pr("feat") == 9
    assert forge.GitHub(FakeGh({"pr list": []})).find_pr("feat") is None


def test_reply_posts_to_the_comment_thread():
    gh = FakeGh()
    forge.GitHub(gh).reply(5, 501, "Fixed in abc123.")
    argv, stdin = gh.calls[0]
    assert "repos/{owner}/{repo}/pulls/5/comments/501/replies" in argv
    assert json.loads(stdin or "") == {"body": "Fixed in abc123."}


def test_resolve_threads_resolves_only_open_threads_of_given_comments():
    threads = {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [
        {"id": "T1", "isResolved": False, "comments": {"nodes": [{"databaseId": 501}]}},
        {"id": "T2", "isResolved": False, "comments": {"nodes": [{"databaseId": 999}]}},
        {"id": "T3", "isResolved": True, "comments": {"nodes": [{"databaseId": 502}]}}]}}}}}
    gh = FakeGh({"reviewThreads(": threads})
    assert forge.GitHub(gh).resolve_threads(5, [501, 502]) == 1
    mutations = [c for c in gh.calls if "resolveReviewThread" in " ".join(c[0])]
    assert len(mutations) == 1 and "T1" in " ".join(mutations[0][0])


def test_host_detection_is_injectable():
    assert isinstance(forge.for_remote("git@github.com:org/repo.git", FakeGh()), forge.GitHub)
    assert isinstance(forge.for_remote("https://github.com/org/repo", FakeGh()), forge.GitHub)
    assert forge.for_remote("git@gitlab.com:org/repo.git", FakeGh()) is None
    assert forge.for_remote("", FakeGh()) is None
    # a different host check can be passed in, for tests or another forge
    assert forge.for_remote("ssh://ghe.local/o/r", FakeGh(), is_github=lambda url: True) is not None


def test_runner_failure_raises_forge_error():
    def boom(argv, stdin=None, cwd=None):
        return subprocess.CompletedProcess(argv, 1, "", "HTTP 422")
    with pytest.raises(forge.ForgeError, match="422"):
        forge.GitHub(boom).find_pr("x")
