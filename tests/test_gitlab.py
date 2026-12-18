"""Posting review rounds on a GitLab merge request. A fake runner stands in for `glab`: no network, no glab."""

import json
import subprocess
from urllib.parse import unquote

import pytest

from moshpit.integrations import forge, gitlab, review_post

PATCH = "@@ -10,3 +10,4 @@ def f():\n a\n+b\n c\n d\n"  # new lines 10..13
SHAS = {"head_commit_sha": "h" * 8, "base_commit_sha": "b" * 8, "start_commit_sha": "s" * 8}
REVIEW = {"verdict": "changes", "summary": "Two things to fix.", "findings": [
    {"severity": "blocking", "file": "src/a.py", "line": 12, "text": "Off by one."},
    {"severity": "advisory", "file": None, "line": None, "text": "Consider a shorter name."}]}


class FakeGlab:
    """Answers glab api calls from state, like a small GitLab. Records every call."""

    def __init__(self, mrs=None, diff_pages=None, discussions=None, reject_lines=(), fail=None, fail_discussion_at=None):
        self.calls: list[tuple[str, str, dict]] = []  # (method, path, body)
        self.argvs: list[list[str]] = []
        self.mrs = [{"iid": 7}] if mrs is None else mrs
        self.diff_pages = [[{"old_path": "src/a.py", "new_path": "src/a.py", "diff": PATCH}]] if diff_pages is None else diff_pages
        self.discussions: list[dict] = discussions or []
        self.reject_lines, self.fail = set(reject_lines), fail or {}
        self.notes: list[dict] = []
        self.resolved: list[str] = []
        self.n = 0
        self.created: list[int] = []  # lines of the discussions that exist
        self.fail_discussion_at, self.attempts = fail_discussion_at, 0

    def __call__(self, argv, stdin=None, cwd=None):
        self.argvs.append(list(argv))
        assert argv[:2] == ["glab", "api"]
        method = argv[argv.index("--method") + 1] if "--method" in argv else ("POST" if stdin else "GET")
        path = unquote(argv[2])
        body = json.loads(stdin) if stdin else {}
        self.calls.append((method, path, body))
        for key, stderr in self.fail.items():
            if key in f"{method} {path}":
                return subprocess.CompletedProcess(argv, 1, "", stderr)
        out = self.answer(method, path.split("?")[0], body)
        if isinstance(out, subprocess.CompletedProcess):
            return out
        return subprocess.CompletedProcess(argv, 0, out if isinstance(out, str) else json.dumps(out), "")

    def answer(self, method, path, body):
        p = path.removeprefix("projects/:id/")
        if p == "merge_requests":
            return self.mrs
        if p.endswith("/versions"):
            return [SHAS]
        if p.endswith("/diffs"):
            return "".join(json.dumps(pg) for pg in self.diff_pages)  # glab prints pages one after the other
        if p.endswith("/discussions") and method == "GET":
            return "".join(json.dumps(pg) for pg in (self.discussions or [[]]))
        if p.endswith("/discussions") and method == "POST":
            pos = body.get("position")
            self.attempts += 1
            if self.attempts == self.fail_discussion_at:
                return subprocess.CompletedProcess([], 1, "", "HTTP 502")
            if pos and pos["new_line"] in self.reject_lines:
                return subprocess.CompletedProcess([], 1, "", "400 line_code can't be blank for /home/zed/x")
            self.n += 1
            self.created.append(pos["new_line"] if pos else 0)
            return {"id": f"d{self.n}", "notes": [{"id": 1000 + self.n}]}
        if p.endswith("/notes") and "/discussions/" not in p:
            self.n += 1
            self.notes.append(body)
            return {"id": 900 + self.n}
        if "/discussions/" in p and p.endswith("/notes"):
            return {"id": 5000}
        if "/discussions/" in p and method == "PUT":
            self.resolved.append(p.split("/discussions/")[1])
            return {}
        raise AssertionError(f"unexpected call {method} {path}")

    def writes(self):
        return [(m, p, b) for m, p, b in self.calls if m != "GET"]


def disc(did, first_note, resolved=False, resolvable=True):
    return {"id": did, "notes": [{"id": first_note, "resolvable": resolvable, "resolved": resolved}]}


# the merge request of a branch -----------------------------------------------------------------------------------

def test_find_mr_by_branch_and_none_when_absent():
    g = FakeGlab()
    assert gitlab.GitLab(g, cwd="/repo").find_pr("feat/x y") == 7
    assert "source_branch=feat%2Fx%20y" in g.argvs[0][2] and "state=opened" in g.argvs[0][2]
    assert gitlab.GitLab(FakeGlab(mrs=[])).find_pr("feat") is None


# the review note and the inline discussions ----------------------------------------------------------------------

def test_verdict_and_summary_go_as_a_note_and_findings_on_lines_as_discussions_with_a_position():
    g = FakeGlab()
    posted = gitlab.GitLab(g, cwd="/repo").post_review(7, REVIEW)
    disc_calls = [c for c in g.writes() if c[1].endswith("/discussions")]
    assert len(disc_calls) == 1
    pos = disc_calls[0][2]["position"]
    assert pos == {"position_type": "text", "base_sha": "b" * 8, "start_sha": "s" * 8, "head_sha": "h" * 8,
                   "old_path": "src/a.py", "new_path": "src/a.py", "new_line": 12}
    assert disc_calls[0][2]["body"] == "**Blocking.** Off by one."
    assert len(g.notes) == 1 and g.notes[0]["body"].startswith("Verdict: changes requested")
    assert "Consider a shorter name." in g.notes[0]["body"] and "Off by one." not in g.notes[0]["body"]
    assert g.writes()[-1][1].endswith("/notes")  # the note comes last: it lists what could not be placed
    assert posted == {"review_id": 902, "comments": {0: 1001}}


def test_approve_verdict_is_only_words_in_the_note():
    g = FakeGlab()
    gitlab.GitLab(g).post_review(7, {"verdict": "approve", "summary": "ok", "findings": []})
    assert g.notes[0]["body"].startswith("Verdict: approved")
    assert not any("approve" in " ".join(a) for a in g.argvs)  # no merge request approval call


def test_finding_outside_the_mr_diff_goes_in_the_body_and_the_round_is_posted():
    review = {"verdict": "changes", "summary": "s", "findings": [
        {"severity": "blocking", "file": "src/a.py", "line": 12, "text": "In the diff."},
        {"severity": "blocking", "file": "src/a.py", "line": 99, "text": "Not in the diff."},
        {"severity": "advisory", "file": "src/other.py", "line": 1, "text": "File not in the MR."}]}
    g = FakeGlab()
    posted = gitlab.GitLab(g, cwd="/repo").post_review(7, review)
    assert [c[2]["position"]["new_line"] for c in g.writes() if c[1].endswith("/discussions")] == [12]
    assert "`src/a.py:99`" in g.notes[0]["body"] and "Not in the diff." in g.notes[0]["body"]
    assert "File not in the MR." in g.notes[0]["body"]
    assert posted["comments"] == {0: 1001}


def test_a_rejected_position_falls_back_to_the_body_without_failing_the_round():
    review = {"verdict": "changes", "summary": "s", "findings": [
        {"severity": "blocking", "file": "src/a.py", "line": 11, "text": "Rejected."},
        {"severity": "blocking", "file": "src/a.py", "line": 12, "text": "Accepted."}]}
    g = FakeGlab(reject_lines={11})
    posted = gitlab.GitLab(g, cwd="/repo").post_review(7, review)
    assert posted["comments"] == {1: 1001}  # finding 1 is the only discussion
    assert "`src/a.py:11`" in g.notes[0]["body"] and "Rejected." in g.notes[0]["body"]
    assert "Accepted." not in g.notes[0]["body"]
    assert "zed" not in json.dumps(g.notes)  # the error text of glab is never copied into the post


def test_when_the_mr_versions_are_unknown_every_finding_goes_in_the_body():
    g = FakeGlab(fail={"/versions": "HTTP 500"})
    posted = gitlab.GitLab(g, cwd="/repo").post_review(7, REVIEW)
    assert not [c for c in g.writes() if c[1].endswith("/discussions")]
    assert "Off by one." in g.notes[0]["body"] and posted["comments"] == {}


def test_a_failing_note_raises_so_the_round_is_not_recorded():
    g = FakeGlab(fail={"POST projects/:id/merge_requests/7/notes": "HTTP 403"})
    with pytest.raises(forge.ForgeError, match="403"):
        gitlab.GitLab(g, cwd="/repo").post_review(7, REVIEW)


def test_diffs_are_read_from_every_page():
    g = FakeGlab(diff_pages=[[{"old_path": "x.py", "new_path": "x.py", "diff": "@@ -1 +1 @@\n-a\n+b\n"}],
                             [{"old_path": "src/a.py", "new_path": "src/a.py", "diff": PATCH}]])
    gitlab.GitLab(g, cwd="/repo").post_review(7, REVIEW)
    assert any(c[1].endswith("/discussions") for c in g.writes())  # src/a.py is on page 2
    assert any("--paginate" in a for a in g.argvs)


def test_a_renamed_file_uses_its_old_path_in_the_position():
    g = FakeGlab(diff_pages=[[{"old_path": "src/old.py", "new_path": "src/a.py", "diff": PATCH}]])
    gitlab.GitLab(g, cwd="/repo").post_review(7, REVIEW)
    pos = [c for c in g.writes() if c[1].endswith("/discussions")][0][2]["position"]
    assert (pos["old_path"], pos["new_path"]) == ("src/old.py", "src/a.py")


def test_posted_text_has_no_attribution_and_no_home_paths():
    review = {"verdict": "approve", "summary": "Fine. Generated with Claude Code\n/home/zed/secret/x.py",
              "findings": [{"severity": "advisory", "file": "src/a.py", "line": 12,
                            "text": "Co-Authored-By: Claude <n@a.com>\nreal /home/zed/p/y.py"}]}
    g = FakeGlab()
    gitlab.GitLab(g, cwd="/repo").post_review(7, review)
    out = json.dumps([c[2] for c in g.writes()])
    assert "Claude" not in out and "Generated with" not in out and "zed" not in out and "real" in out


def test_reply_text_is_scrubbed_too():
    g = FakeGlab(discussions=[[disc("dA", 1001)]])
    gitlab.GitLab(g).reply(7, 1001, "Fixed in abc. /home/zed/x")
    assert "zed" not in json.dumps(g.writes())


# replies and resolving -------------------------------------------------------------------------------------------

def test_reply_goes_on_the_discussion_that_starts_with_the_comment():
    g = FakeGlab(discussions=[[disc("dA", 1001), disc("dB", 1002)]])
    gitlab.GitLab(g).reply(7, 1002, "Fixed in abc123.")
    assert g.writes() == [("POST", "projects/:id/merge_requests/7/discussions/dB/notes", {"body": "Fixed in abc123."})]


def test_reply_to_a_missing_discussion_is_an_error():
    with pytest.raises(forge.ForgeError, match="discussion"):
        gitlab.GitLab(FakeGlab(discussions=[[disc("dA", 1001)]])).reply(7, 4242, "x")


def test_resolve_resolves_only_open_discussions_of_the_given_comments_across_pages():
    pages = [[disc("dA", 1001), disc("dX", 77)], [disc("dB", 1002, resolved=True), disc("dC", 1003)]]
    g = FakeGlab(discussions=pages)
    assert gitlab.GitLab(g).resolve_threads(7, [1001, 1002, 1003]) == 2
    assert g.resolved == ["dA", "dC"]  # dX is somebody else's; dB is resolved already
    assert ("PUT", "projects/:id/merge_requests/7/discussions/dA", {"resolved": True}) in g.writes()


def test_discussion_listing_is_paged():
    g = FakeGlab(discussions=[[disc("dA", 1001)], [disc("dB", 1002)]])
    assert gitlab.GitLab(g).resolve_threads(7, [1002]) == 1
    assert any("--paginate" in a for a in g.argvs)


def test_a_discussion_that_cannot_be_resolved_is_skipped():
    g = FakeGlab(discussions=[[disc("dA", 1001, resolvable=False)]])
    assert gitlab.GitLab(g).resolve_threads(7, [1001]) == 0


# errors ----------------------------------------------------------------------------------------------------------

def test_runner_failure_raises_forge_error_without_paths():
    def boom(argv, stdin=None, cwd=None):
        return subprocess.CompletedProcess(argv, 1, "", "HTTP 422 /home/zed/x/a.py")
    with pytest.raises(forge.ForgeError) as e:
        gitlab.GitLab(boom).find_pr("x")
    assert "422" in str(e.value) and "zed" not in str(e.value)


def test_output_that_is_not_json_raises_forge_error():
    def odd(argv, stdin=None, cwd=None):
        return subprocess.CompletedProcess(argv, 0, "<html>", "")
    with pytest.raises(forge.ForgeError, match="JSON"):
        gitlab.GitLab(odd).find_pr("x")


# the host check --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("url", ["git@gitlab.com:org/repo.git", "https://gitlab.com/org/repo", "ssh://git@gitlab.com/o/r.git",
                                 "https://user@gitlab.corp.example/g/r.git", "git@gitlab.internal:g/sub/r.git"])
def test_gitlab_hosts_are_recognised(url):
    assert isinstance(forge.for_remote(url, FakeGlab()), gitlab.GitLab)


@pytest.mark.parametrize("url", ["git@github.com:org/repo.git", "https://bitbucket.org/o/r", "https://git.corp.example/o/r",
                                 "https://example.com/gitlab.com/r", "https://evil.test/?h=gitlab.com", "", "/local/path"])
def test_other_hosts_are_not_gitlab(url):
    assert not isinstance(forge.for_remote(url, FakeGlab()), gitlab.GitLab)


def test_github_is_still_github_and_the_gitlab_check_is_injectable():
    assert isinstance(forge.for_remote("git@github.com:o/r.git", FakeGlab()), forge.GitHub)
    assert isinstance(forge.for_remote("https://git.corp.example/o/r", FakeGlab(), is_gitlab=lambda u: True), gitlab.GitLab)


# rounds through review_post --------------------------------------------------------------------------------------

@pytest.fixture
def proj(conn, tmp_path):
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', ?, 't')", (str(tmp_path),))
    conn.commit()
    return conn


def actions(conn):
    return [r["action"] for r in conn.execute("SELECT action FROM audit_event ORDER BY rowid")]


def host(g):
    return gitlab.GitLab(g, cwd="/repo")


def test_round_is_saved_posted_and_recorded(proj, tmp_path):
    g = FakeGlab()
    out = review_post.post_round(proj, tmp_path / "data", "p", "T-1", "u1", REVIEW, "feat", host(g))
    assert out == {"outcome": "posted", "pr": 7}
    assert (tmp_path / "data" / "reviews" / "p" / "T-1" / "u1.json").exists()
    row = proj.execute("SELECT * FROM review_post WHERE review_uid = 'u1'").fetchone()
    assert row["pr"] == 7 and json.loads(row["comments"]) == {"0": 1001}


def test_no_mr_means_nothing_posted_and_one_audit_row(proj, tmp_path):
    g = FakeGlab(mrs=[])
    out = review_post.post_round(proj, tmp_path / "data", "p", "T-1", "u1", REVIEW, "feat", host(g))
    assert out["outcome"] == "no_pr" and not g.writes()
    assert actions(proj) == ["review not posted"]


def test_a_non_gitlab_origin_posts_nothing_and_audits_once(proj, tmp_path):
    out = review_post.post_round(proj, tmp_path / "data", "p", "T-1", "u1", REVIEW, "feat",
                                 forge.for_remote("https://git.corp.example/o/r", FakeGlab()))
    assert out["outcome"] == "no_forge" and actions(proj) == ["review not posted"]


def test_the_same_switch_turns_gitlab_posting_off(proj, tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "integrations.yaml").write_text("p:\n  review_posting:\n    enabled: false\n")
    g = FakeGlab()
    out = review_post.post_round(proj, tmp_path / "data", "p", "T-1", "u1", REVIEW, "feat", host(g))
    assert out["outcome"] == "disabled" and not g.calls and actions(proj) == ["review not posted"]
    assert not (tmp_path / "data" / "reviews").exists()


def test_a_failed_post_audits_without_paths_and_the_file_is_kept(proj, tmp_path):
    g = FakeGlab(fail={"POST projects/:id/merge_requests/7/notes": "HTTP 500 /home/zed/x"})
    out = review_post.post_round(proj, tmp_path / "data", "p", "T-1", "u1", REVIEW, "feat", host(g))
    assert out["outcome"] == "failed" and "zed" not in json.dumps(out)
    assert (tmp_path / "data" / "reviews" / "p" / "T-1" / "u1.json").exists()
    assert "zed" not in json.dumps([dict(r) for r in proj.execute("SELECT * FROM audit_event")])


def test_fix_round_replies_once_per_comment_with_the_sha_or_the_next_push(proj, tmp_path):
    g = FakeGlab()
    review_post.post_round(proj, tmp_path / "data", "p", "T-1", "u1", REVIEW, "feat", host(g))
    g.discussions = [[disc("d1", 1001)]]
    assert review_post.reply_fixed(proj, "p", "T-1", "abc123", "feat", host(g), pushed=True) == {"replied": 1}
    assert review_post.reply_fixed(proj, "p", "T-1", "abc123", "feat", host(g), pushed=True) == {"replied": 0}
    replies = [b["body"] for m, p, b in g.writes() if "/discussions/d1/notes" in p]
    assert len(replies) == 1 and replies[0].startswith("Fixed in abc123.")

    g2 = FakeGlab()
    review_post.post_round(proj, tmp_path / "data", "p", "T-1", "u2", REVIEW, "feat", host(g2))
    g2.discussions = [[disc("d1", 1001)]]
    review_post.reply_fixed(proj, "p", "T-1", "abc123", "feat", host(g2), pushed=False)
    assert [b["body"] for m, p, b in g2.writes() if "/discussions/d1/notes" in p][0].startswith("Fixed in the next push.")


def test_a_reply_that_failed_is_retried_without_repeating_the_others(proj, tmp_path):
    review = {"verdict": "changes", "summary": "s", "findings": [
        {"severity": "blocking", "file": "src/a.py", "line": 12, "text": "one"},
        {"severity": "blocking", "file": "src/a.py", "line": 13, "text": "two"}]}
    g = FakeGlab()
    review_post.post_round(proj, tmp_path / "data", "p", "T-1", "u1", review, "feat", host(g))
    g.discussions = [[disc("d1", 1001), disc("d2", 1002)]]
    g.fail = {"discussions/d2/notes": "HTTP 502"}
    assert review_post.reply_fixed(proj, "p", "T-1", "abc", "feat", host(g), pushed=True) == {"replied": 1}
    g.fail = {}
    assert review_post.reply_fixed(proj, "p", "T-1", "abc", "feat", host(g), pushed=True) == {"replied": 1}
    sent = [p for m, p, b in g.writes() if p.endswith("/notes") and "/discussions/" in p]
    assert sent.count("projects/:id/merge_requests/7/discussions/d1/notes") == 1


def test_an_approving_round_resolves_earlier_discussions_but_not_its_own(proj, tmp_path):
    g = FakeGlab()
    review_post.post_round(proj, tmp_path / "data", "p", "T-1", "u1", REVIEW, "feat", host(g))  # discussion 1001
    approve = {"verdict": "approve", "summary": "Good.", "findings": [
        {"severity": "advisory", "file": "src/a.py", "line": 13, "text": "Nit."}]}
    g.discussions = [[disc("d1", 1001), disc("d2", 1003)]]  # d2 is created by the approving round below
    out = review_post.post_round(proj, tmp_path / "data", "p", "T-1", "u2", approve, "feat", host(g))
    assert out["resolved"] == 1 and g.resolved == ["d1"]
    assert json.loads(proj.execute("SELECT comments FROM review_post WHERE review_uid = 'u2'").fetchone()["comments"]) == {"0": 1003}




# a retry of the same round ---------------------------------------------------------------------------------------

THREE = {"verdict": "changes", "summary": "s", "findings": [
    {"severity": "blocking", "file": "src/a.py", "line": ln, "text": f"finding {ln}"} for ln in (11, 12, 13)]}


def discussion_posts(g):
    return [c[2]["position"]["new_line"] for c in g.writes() if c[1].endswith("/discussions")]


def rows(conn):
    return conn.execute("SELECT * FROM review_post").fetchall()


def test_summary_note_fails_then_a_retry_posts_only_the_note(proj, tmp_path):
    g = FakeGlab(fail={"POST projects/:id/merge_requests/7/notes": "HTTP 502"})
    out = review_post.post_round(proj, tmp_path / "data", "p", "T-1", "u1", THREE, "feat", host(g))
    assert out["outcome"] == "failed"
    row = rows(proj)[0]  # the discussions are recorded before the note
    assert row["github_review_id"] is None and len(json.loads(row["comments"])) == 3
    g.fail = {}
    out = review_post.post_round(proj, tmp_path / "data", "p", "T-1", "u1", THREE, "feat", host(g))
    assert out == {"outcome": "posted", "pr": 7}
    assert g.created == [11, 12, 13] and discussion_posts(g) == [11, 12, 13]  # no duplicate discussions
    assert len(g.notes) == 1 and len(rows(proj)) == 1  # one note exists
    assert rows(proj)[0]["github_review_id"] and len(json.loads(rows(proj)[0]["comments"])) == 3
    assert "finding 12" not in g.notes[-1]["body"]  # they are discussions, not body text


def test_a_discussion_that_fails_midway_then_a_retry_posts_the_rest(proj, tmp_path):
    g = FakeGlab(fail_discussion_at=2)
    out = review_post.post_round(proj, tmp_path / "data", "p", "T-1", "u1", THREE, "feat", host(g))
    assert out["outcome"] == "failed" and not g.notes
    assert json.loads(rows(proj)[0]["comments"]) == {"0": 1001}
    out = review_post.post_round(proj, tmp_path / "data", "p", "T-1", "u1", THREE, "feat", host(g))
    assert out["outcome"] == "posted"
    assert g.created == [11, 12, 13]  # 12 was tried twice (the first try failed) and exists once
    assert sorted(json.loads(rows(proj)[0]["comments"])) == ["0", "1", "2"] and len(g.notes) == 1


def test_a_round_that_is_already_posted_is_not_posted_again(proj, tmp_path):
    g = FakeGlab()
    review_post.post_round(proj, tmp_path / "data", "p", "T-1", "u1", REVIEW, "feat", host(g))
    before = len(g.writes())
    out = review_post.post_round(proj, tmp_path / "data", "p", "T-1", "u1", REVIEW, "feat", host(g))
    assert out == {"outcome": "posted", "pr": 7} and len(g.writes()) == before


def test_replies_reach_the_discussions_recorded_before_a_failed_note(proj, tmp_path):
    g = FakeGlab(fail={"POST projects/:id/merge_requests/7/notes": "HTTP 502"})
    review_post.post_round(proj, tmp_path / "data", "p", "T-1", "u1", THREE, "feat", host(g))
    g.fail = {}
    g.discussions = [[disc("d1", 1001), disc("d2", 1002), disc("d3", 1003)]]
    assert review_post.reply_fixed(proj, "p", "T-1", "abc", "feat", host(g), pushed=True) == {"replied": 3}
