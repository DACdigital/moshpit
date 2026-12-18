"""Review rounds on a pull request: post, reply in the fix round, resolve on approval. A fake forge, no gh."""

import json

import pytest

from moshpit.integrations import forge, review_post


class FakeForge:
    def __init__(self, pr=5, fail=False):
        self.pr, self.fail, self.posted, self.replies, self.resolved = pr, fail, [], [], []

    def find_pr(self, branch):
        return self.pr

    def post_review(self, pr, review):
        if self.fail:
            raise forge.ForgeError("boom")
        self.posted.append((pr, review))
        n = len(self.posted)
        return {"review_id": 70 + n, "comments": {0: 500 + n} if review["findings"] else {}}

    def reply(self, pr, comment_id, body):
        self.replies.append((pr, comment_id, body))

    def resolve_threads(self, pr, ids):
        self.resolved.append((pr, list(ids)))
        return len(ids)


CHANGES = {"verdict": "changes", "summary": "Fix it.", "findings": [
    {"severity": "blocking", "file": "a.py", "line": 3, "text": "Bad."}]}
APPROVE = {"verdict": "approve", "summary": "Good now.", "findings": []}


@pytest.fixture
def proj(conn, tmp_path):
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', ?, 't')", (str(tmp_path),))
    conn.commit()
    return conn


def audits(conn):
    return [r["action"] for r in conn.execute("SELECT action FROM audit_event ORDER BY rowid")]


def test_post_round_saves_file_posts_and_records(proj, tmp_path):
    f = FakeForge()
    out = review_post.post_round(proj, tmp_path / "data", "p", "T-1", "u1", CHANGES, "feat", f)
    assert out["outcome"] == "posted" and out["pr"] == 5
    assert (tmp_path / "data" / "reviews" / "p" / "T-1" / "u1.json").exists()
    row = proj.execute("SELECT * FROM review_post WHERE review_uid = 'u1'").fetchone()
    assert row["pr"] == 5 and row["github_review_id"] == 71 and json.loads(row["comments"]) == {"0": 501}
    assert "posted review" in audits(proj)


def test_no_pr_or_no_forge_skips_with_audit_and_never_raises(proj, tmp_path):
    assert review_post.post_round(proj, tmp_path, "p", "T-1", "u1", CHANGES, "feat", FakeForge(pr=None))["outcome"] == "no_pr"
    assert review_post.post_round(proj, tmp_path, "p", "T-1", "u2", CHANGES, "feat", None)["outcome"] == "no_forge"
    assert review_post.post_round(proj, tmp_path, "p", "T-1", "u3", CHANGES, "feat", FakeForge(fail=True))["outcome"] == "failed"
    assert audits(proj).count("review not posted") == 3
    assert proj.execute("SELECT COUNT(*) FROM review_post").fetchone()[0] == 0


def test_file_is_saved_even_when_posting_fails(proj, tmp_path):
    review_post.post_round(proj, tmp_path, "p", "T-1", "u3", CHANGES, "feat", FakeForge(fail=True))
    assert (tmp_path / "reviews" / "p" / "T-1" / "u3.json").exists()


def test_fix_round_replies_once_per_open_comment_with_the_commit(proj, tmp_path):
    f = FakeForge()
    review_post.post_round(proj, tmp_path, "p", "T-1", "u1", CHANGES, "feat", f)
    assert review_post.reply_fixed(proj, "p", "T-1", "abc1234", "feat", f)["replied"] == 1
    assert f.replies == [(5, 501, "Fixed in abc1234. A new review follows.")]
    assert review_post.reply_fixed(proj, "p", "T-1", "def5678", "feat", f)["replied"] == 0  # not twice


def test_approval_resolves_all_open_threads_of_the_task(proj, tmp_path):
    f = FakeForge()
    review_post.post_round(proj, tmp_path, "p", "T-1", "u1", CHANGES, "feat", f)
    review_post.post_round(proj, tmp_path, "p", "T-1", "u2", {**CHANGES, "findings": [
        {"severity": "blocking", "file": "b.py", "line": 1, "text": "Also bad."}]}, "feat", f)
    review_post.post_round(proj, tmp_path, "p", "T-1", "u3", APPROVE, "feat", f)
    assert f.resolved == [(5, [501, 502])]
    assert review_post.resolve_on_approve(proj, "p", "T-1", "feat", f)["resolved"] == 0  # already done


def test_changes_verdict_does_not_resolve(proj, tmp_path):
    f = FakeForge()
    review_post.post_round(proj, tmp_path, "p", "T-1", "u1", CHANGES, "feat", f)
    assert f.resolved == []


def test_origin_url_comes_from_the_repo(repo):
    from tests.conftest import run_git
    assert review_post.origin_url(repo) == ""
    run_git(repo, "remote", "add", "origin", "git@github.com:o/r.git")
    assert review_post.origin_url(repo) == "git@github.com:o/r.git"
