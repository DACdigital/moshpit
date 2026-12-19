"""Review rounds on a pull request: post, reply in the fix round, resolve on approval. A fake forge, no gh."""

import json

import pytest

from moshpit.integrations import forge, review_post


class FakeForge:
    def __init__(self, pr=5, fail=False, unknown=False, reply_fails_at=None):
        self.pr, self.fail, self.posted, self.replies, self.resolved = pr, fail, [], [], []
        self.unknown, self.reply_fails_at = unknown, reply_fails_at

    def find_pr(self, branch):
        return self.pr

    def find_posted(self, pr, review, uid, known):
        return None

    def post_review(self, pr, review, uid=None, done=None, on_comment=None):
        if self.fail:
            raise forge.ForgeError("boom")
        self.posted.append((pr, review))
        n = len(self.posted)
        if self.unknown:  # the review is posted but its comments could not be listed
            return {"review_id": 70 + n, "comments": {}, "unknown_comments": True}
        return {"review_id": 70 + n, "comments": {i: 500 + n + 10 * i for i in range(len(review["findings"]))}}

    def reply(self, pr, comment_id, body):
        if self.reply_fails_at is not None and len(self.replies) == self.reply_fails_at:
            self.reply_fails_at = None
            raise forge.ForgeError("HTTP 502")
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
    assert review_post.reply_fixed(proj, "p", "T-1", "abc1234", "feat", f, pushed=True)["replied"] == 1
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


THREE = {"verdict": "changes", "summary": "Three.", "findings": [
    {"severity": "blocking", "file": "a.py", "line": 1, "text": "one"},
    {"severity": "advisory", "file": "a.py", "line": 2, "text": "two, advisory"},
    {"severity": "blocking", "file": "a.py", "line": 3, "text": "three"}]}


def test_approval_leaves_its_own_advisory_threads_open(proj, tmp_path):
    f = FakeForge()
    review_post.post_round(proj, tmp_path, "p", "T-1", "u1", CHANGES, "feat", f)  # comment 501
    approve = {"verdict": "approve", "summary": "ok", "findings": [
        {"severity": "advisory", "file": "a.py", "line": 9, "text": "nit"}]}  # comment 502
    review_post.post_round(proj, tmp_path, "p", "T-1", "u2", approve, "feat", f)
    assert f.resolved == [(5, [501])]  # the approval's own comment 502 stays open


def test_replies_go_to_every_finding_blocking_or_not(proj, tmp_path):
    f = FakeForge()
    review_post.post_round(proj, tmp_path, "p", "T-1", "u1", THREE, "feat", f)  # ids 501, 511, 521; 511 is advisory
    review_post.reply_fixed(proj, "p", "T-1", "abc", "feat", f, pushed=True)
    assert [r[1] for r in f.replies] == [501, 511, 521]
    assert all(r[2].startswith("Fixed in abc.") for r in f.replies)


def test_an_advisory_only_round_gets_replies_too(proj, tmp_path):
    f = FakeForge()
    advisory = {"verdict": "approve", "summary": "ok", "findings": [
        {"severity": "advisory", "file": "a.py", "line": 9, "text": "nit"}]}
    review_post.post_round(proj, tmp_path, "p", "T-1", "u1", advisory, "feat", f)
    assert review_post.reply_fixed(proj, "p", "T-1", "abc", "feat", f, pushed=False)["replied"] == 1
    assert f.replies[0][2] == "Fixed in the next push. A new review follows."


def test_a_reply_that_failed_is_retried_without_repeating_the_others(proj, tmp_path):
    f = FakeForge(reply_fails_at=1)
    review_post.post_round(proj, tmp_path, "p", "T-1", "u1", THREE, "feat", f)
    assert review_post.reply_fixed(proj, "p", "T-1", "abc", "feat", f, pushed=True)["replied"] == 1
    assert "review reply failed" in audits(proj)
    assert review_post.reply_fixed(proj, "p", "T-1", "def", "feat", f, pushed=True)["replied"] == 2
    assert [r[1] for r in f.replies] == [501, 511, 521]  # each comment once
    assert review_post.reply_fixed(proj, "p", "T-1", "ghi", "feat", f, pushed=True)["replied"] == 0


def test_reply_names_the_commit_only_when_it_is_on_the_remote(proj, tmp_path):
    f = FakeForge()
    review_post.post_round(proj, tmp_path, "p", "T-1", "u1", CHANGES, "feat", f)
    review_post.reply_fixed(proj, "p", "T-1", "abc1234", "feat", f, pushed=False)
    assert f.replies[0][2] == "Fixed in the next push. A new review follows."
    assert "abc1234" not in f.replies[0][2]


def test_sha_on_remote_uses_remote_tracking_branches(repo, tmp_path):
    from tests.conftest import run_git
    sha = run_git(repo, "rev-parse", "--short", "HEAD").strip()
    assert review_post.sha_on_remote(repo, sha) is False
    bare = tmp_path / "bare.git"
    run_git(tmp_path, "init", "-q", "--bare", str(bare))
    run_git(repo, "remote", "add", "origin", str(bare))
    run_git(repo, "push", "-q", "origin", "main")
    assert review_post.sha_on_remote(repo, sha) is True


def test_unknown_comment_ids_still_record_the_round_as_posted(proj, tmp_path):
    f = FakeForge(unknown=True)
    out = review_post.post_round(proj, tmp_path, "p", "T-1", "u1", CHANGES, "feat", f)
    assert out["outcome"] == "posted"
    row = proj.execute("SELECT * FROM review_post WHERE review_uid = 'u1'").fetchone()
    assert row["github_review_id"] == 71 and json.loads(row["comments"]) == {}
    # a second post of the same round is refused by the table, not repeated on the host
    assert audits(proj).count("posted review") == 1


def test_a_database_failure_after_the_post_is_not_a_reason_to_post_again(proj, tmp_path):
    f = FakeForge()
    review_post.post_round(proj, tmp_path, "p", "T-1", "u1", CHANGES, "feat", f)
    out = review_post.post_round(proj, tmp_path, "p", "T-1", "u1", CHANGES, "feat", f)  # same uid: already posted
    assert out["outcome"] == "posted" and len(f.posted) == 1


def test_audit_error_text_has_no_home_path(proj, tmp_path):
    class Boom(FakeForge):
        def post_review(self, pr, review, uid=None, done=None, on_comment=None):
            raise forge.ForgeError("bad path /home/zed/x/a.py")
    review_post.post_round(proj, tmp_path, "p", "T-1", "u1", CHANGES, "feat", Boom())
    detail = proj.execute("SELECT detail FROM audit_event WHERE action = 'review not posted'").fetchone()["detail"]
    assert "zed" not in detail


def test_a_version_17_database_gets_the_new_columns(tmp_path):
    import sqlite3

    from moshpit import db
    path = tmp_path / "old.db"
    db.init_db(path)
    c = sqlite3.connect(path)
    c.executescript("DROP TABLE review_post; CREATE TABLE review_post (project_id TEXT NOT NULL, review_uid TEXT PRIMARY KEY,"
                    " task_id TEXT NOT NULL, pr INTEGER NOT NULL, github_review_id INTEGER, comments TEXT NOT NULL DEFAULT '{}',"
                    " replied INTEGER NOT NULL DEFAULT 0, resolved INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);"
                    " DELETE FROM schema_version; INSERT INTO schema_version VALUES (17);")
    c.commit()
    c.close()
    db.init_db(path)
    cols = {r[1] for r in sqlite3.connect(path).execute("PRAGMA table_info(review_post)")}
    assert {"blocking", "replied_ids"} <= cols


# the review_posting switch in integrations.yaml ------------------------------------------------------------------

def write_cfg(data_dir, text):
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "integrations.yaml").write_text(text)


class CountingForge(FakeForge):
    def __init__(self):
        super().__init__()
        self.calls = 0

    def find_pr(self, branch):
        self.calls += 1
        return super().find_pr(branch)


def test_posting_is_on_by_default(tmp_path):
    from moshpit.integrations import config
    assert config.review_posting_enabled(tmp_path / "none", "p") is True  # no file
    write_cfg(tmp_path, "p:\n  push: {remote: x}\n")
    assert config.review_posting_enabled(tmp_path, "p") is True  # no section
    assert config.review_posting_enabled(tmp_path, "other") is True  # no project


def test_explicit_on_posts(proj, tmp_path):
    write_cfg(tmp_path, "p:\n  review_posting: {enabled: true}\n")
    assert review_post.post_round(proj, tmp_path, "p", "T-1", "u1", CHANGES, "feat", FakeForge())["outcome"] == "posted"


def test_explicit_off_saves_nothing_calls_nothing_and_audits_once(proj, tmp_path):
    f = FakeForge()
    review_post.post_round(proj, tmp_path, "p", "T-1", "u1", CHANGES, "feat", f)  # posted while on
    write_cfg(tmp_path, "p:\n  review_posting:\n    enabled: false\n")
    off = CountingForge()
    out = review_post.post_round(proj, tmp_path, "p", "T-1", "u2", APPROVE, "feat", off)
    assert out["outcome"] == "disabled"
    assert not (tmp_path / "reviews" / "p" / "T-1" / "u2.json").exists()
    assert off.calls == 0 and off.posted == [] and off.resolved == []
    assert review_post.reply_fixed(proj, "p", "T-1", "abc", "feat", off, pushed=True)["replied"] == 0
    assert review_post.resolve_on_approve(proj, "p", "T-1", "feat", off)["resolved"] == 0
    assert off.replies == [] and off.resolved == []
    rows = [r["detail"] for r in proj.execute("SELECT detail FROM audit_event WHERE action = 'review not posted'")]
    assert len(rows) == 1 and "disabled" in rows[0]


@pytest.mark.parametrize("text, words", [
    ("p:\n  review_posting: {enabled: 'yes'}\n", "enabled must be true or false"),
    ("p:\n  review_posting: false\n", "must be a mapping"),
    ("p:\n  review_posting: {enable: false}\n", "unknown keys: enable"),
])
def test_invalid_value_is_rejected_with_a_clear_message(proj, tmp_path, text, words):
    from moshpit.integrations import config
    write_cfg(tmp_path, text)
    with pytest.raises(config.ConfigError, match=words):
        config.review_posting_enabled(tmp_path, "p")
    f = CountingForge()
    out = review_post.post_round(proj, tmp_path, "p", "T-1", "u1", CHANGES, "feat", f)
    assert out["outcome"] == "invalid_config" and words in out["error"] and "p.review_posting" in out["error"]
    assert f.calls == 0 and not (tmp_path / "reviews").exists()


def test_unreadable_or_unparsable_file_is_invalid_config_not_on(proj, tmp_path):
    from moshpit.integrations import config
    for raw in (b"p: [unclosed\n", b"p:\n  review_posting: \xff\xfe\x00bad\n"):
        (tmp_path / "integrations.yaml").write_bytes(raw)
        with pytest.raises(config.ConfigError, match="cannot be read"):
            config.review_posting_enabled(tmp_path, "p")
        f = CountingForge()
        out = review_post.post_round(proj, tmp_path, "p", "T-1", "u1", CHANGES, "feat", f)
        assert out["outcome"] == "invalid_config" and f.calls == 0 and not (tmp_path / "reviews").exists()


def test_other_read_errors_never_reach_the_caller_and_are_audited(proj, tmp_path, monkeypatch):
    from moshpit.integrations import config
    write_cfg(tmp_path, "p:\n  push: {remote: x}\n")

    def boom(*a, **k):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")
    monkeypatch.setattr(config, "review_posting_enabled", boom)
    f = CountingForge()
    assert review_post.post_round(proj, tmp_path, "p", "T-1", "u1", CHANGES, "feat", f)["outcome"] == "invalid_config"
    assert review_post.reply_fixed(proj, "p", "T-1", "abc", "feat", f, pushed=True) == {"replied": 0}
    assert review_post.resolve_on_approve(proj, "p", "T-1", "feat", f) == {"resolved": 0}
    n = proj.execute("SELECT COUNT(*) FROM audit_event WHERE action = 'review not posted' AND detail LIKE '%invalid_config%'"
                     ).fetchone()[0]
    assert n == 3 and f.calls == 0


def test_open_raising_is_a_config_error_not_an_escape(tmp_path, monkeypatch):
    import os

    from moshpit.integrations import config
    write_cfg(tmp_path, "p:\n  review_posting: true\n")  # the file exists: the failure comes from the open itself
    real_open = os.open

    def boom(path, *a, **k):
        if str(path).endswith("integrations.yaml"):
            raise PermissionError(13, "Permission denied")
        return real_open(path, *a, **k)
    monkeypatch.setattr(os, "open", boom)
    with pytest.raises(config.ConfigError, match="integrations.yaml"):
        config.review_posting_enabled(tmp_path, "p")


def test_load_and_section_name_the_file_when_it_cannot_be_read(tmp_path):
    from moshpit.integrations import config
    assert config.load(tmp_path) == {} and config.section(tmp_path, "p", "push") is None  # missing: off
    for raw in (b"p:\n  push: \xff\xfe\x00bad\n", b"p: [unclosed\n"):
        (tmp_path / "integrations.yaml").write_bytes(raw)
        with pytest.raises(config.ConfigError, match="integrations.yaml"):
            config.load(tmp_path)
        with pytest.raises(config.ConfigError, match="integrations.yaml"):
            config.section(tmp_path, "p", "push")


def test_null_review_posting_counts_as_missing(tmp_path):
    from moshpit.integrations import config
    write_cfg(tmp_path, "p:\n  review_posting:\n")
    assert config.review_posting_enabled(tmp_path, "p") is True


# a post that is on the host is never posted again ----------------------------------------------------------------

class StatefulGh:
    """A small GitHub behind the gh runner: reviews are kept, so a second post would show."""

    def __init__(self):
        self.reviews: list[dict] = []

    def __call__(self, argv, stdin=None, cwd=None):
        import subprocess
        path = argv[2]
        if argv[1] == "pr":  # gh pr list --head <branch>
            out = [{"number": 5}]
        elif path.endswith("/pulls/5/files"):
            out = [[{"filename": "a.py", "patch": "@@ -1,3 +1,4 @@\n a\n+b\n c\n d\n"}]]
        elif "--method" in argv and path.endswith("/pulls/5/reviews"):
            body = json.loads(stdin)
            self.reviews.append({"id": 70 + len(self.reviews) + 1, "body": body["body"], "comments": body["comments"]})
            out = {"id": self.reviews[-1]["id"]}
        elif path.endswith("/pulls/5/reviews"):
            out = [[{"id": r["id"], "body": r["body"]} for r in self.reviews]]
        elif "/reviews/" in path and path.endswith("/comments"):
            rid = int(path.split("/reviews/")[1].split("/")[0])
            r = next(x for x in self.reviews if x["id"] == rid)
            out = [[{"id": 600 + rid + i, "path": c["path"], "line": c["line"]} for i, c in enumerate(r["comments"])]]
        else:
            raise AssertionError(f"unexpected call {argv}")
        return subprocess.CompletedProcess(argv, 0, json.dumps(out), "")


def fail_row_write(monkeypatch, times=None):
    import sqlite3
    real, left = review_post._save, [times]

    def save(conn, pid, tid, uid, pr, review_id, comments, blocking):
        if review_id is not None and (left[0] is None or left[0] > 0):
            if left[0] is not None:
                left[0] -= 1
            raise sqlite3.OperationalError("disk I/O error")
        return real(conn, pid, tid, uid, pr, review_id, comments, blocking)
    monkeypatch.setattr(review_post, "_save", save)
    return real


def test_a_database_failure_after_the_review_does_not_post_it_again(proj, tmp_path, monkeypatch):
    gh = StatefulGh()
    real = fail_row_write(monkeypatch)
    out = review_post.post_round(proj, tmp_path, "p", "T-1", "u1", THREE, "feat", forge.GitHub(gh, cwd="/repo"))
    assert out["outcome"] == "failed" and out["posted"] is True and len(gh.reviews) == 1
    assert gh.reviews[0]["body"].endswith("<!-- review-uid:u1 -->")
    monkeypatch.setattr(review_post, "_save", real)
    out = review_post.post_round(proj, tmp_path, "p", "T-1", "u1", THREE, "feat", forge.GitHub(gh, cwd="/repo"))
    assert out == {"outcome": "posted", "pr": 5} and len(gh.reviews) == 1  # adopted, not posted again
    row = proj.execute("SELECT * FROM review_post WHERE review_uid = 'u1'").fetchone()
    assert row["github_review_id"] == 71 and sorted(json.loads(row["comments"])) == ["0", "1", "2"]


def test_the_row_write_after_the_review_is_tried_twice(proj, tmp_path, monkeypatch):
    gh = StatefulGh()
    fail_row_write(monkeypatch, times=1)
    host = forge.GitHub(gh, cwd="/repo")
    host.find_pr = lambda branch: 5  # type: ignore[method-assign]
    out = review_post.post_round(proj, tmp_path, "p", "T-1", "u1", THREE, "feat", host)
    assert out == {"outcome": "posted", "pr": 5} and len(gh.reviews) == 1
    assert proj.execute("SELECT github_review_id FROM review_post").fetchone()[0] == 71


# the audit after a post is best effort and runs again --------------------------------------------------------------

def fail_audit_once(monkeypatch, action="posted review"):
    real, left = review_post.audit.record, [1]

    def record(conn, pid, act, *a, **k):
        if act == action and left[0]:
            left[0] -= 1
            raise RuntimeError("audit is down")
        return real(conn, pid, act, *a, **k)
    monkeypatch.setattr(review_post.audit, "record", record)


def test_a_failed_success_audit_is_redone_and_the_approval_still_resolves(proj, tmp_path, monkeypatch):
    f = FakeForge()
    review_post.post_round(proj, tmp_path, "p", "T-1", "u1", CHANGES, "feat", f)  # comment 501
    fail_audit_once(monkeypatch)
    out = review_post.post_round(proj, tmp_path, "p", "T-1", "u2", APPROVE, "feat", f)
    assert out["outcome"] == "posted" and f.resolved == [(5, [501])]  # resolve does not wait for the audit
    assert audits(proj).count("posted review") == 1  # the first round's; the approval's audit failed
    out = review_post.post_round(proj, tmp_path, "p", "T-1", "u2", APPROVE, "feat", f)  # retry
    assert out["outcome"] == "posted" and len(f.posted) == 2  # not posted again
    assert audits(proj).count("posted review") == 2  # the missing audit is written now
    assert proj.execute("SELECT audited FROM review_post WHERE review_uid = 'u2'").fetchone()[0] == 1
    post_round_again = review_post.post_round(proj, tmp_path, "p", "T-1", "u2", APPROVE, "feat", f)
    assert post_round_again["outcome"] == "posted" and audits(proj).count("posted review") == 2  # and only once


def test_a_retry_after_a_failed_audit_resolves_when_the_first_call_could_not(proj, tmp_path, monkeypatch):
    f = FakeForge()
    review_post.post_round(proj, tmp_path, "p", "T-1", "u1", CHANGES, "feat", f)
    real = f.resolve_threads

    def down(pr, ids):
        raise forge.ForgeError("HTTP 502")
    f.resolve_threads = down  # type: ignore[method-assign]
    fail_audit_once(monkeypatch)
    review_post.post_round(proj, tmp_path, "p", "T-1", "u2", APPROVE, "feat", f)
    f.resolve_threads = real  # type: ignore[method-assign]
    out = review_post.post_round(proj, tmp_path, "p", "T-1", "u2", APPROVE, "feat", f)
    assert out["resolved"] == 1 and f.resolved == [(5, [501])]


# a partial row (no host review id) is not a posted round -------------------------------------------------------------

def test_reply_and_resolve_skip_a_partial_row_with_one_audit_row_each(proj, tmp_path):
    review_post._save(proj, "p", "T-1", "u1", 5, None, {0: 501}, [])  # what a failed round leaves
    f = FakeForge()
    assert review_post.reply_fixed(proj, "p", "T-1", "abc", "feat", f, pushed=True) == {"replied": 0}
    assert review_post.resolve_on_approve(proj, "p", "T-1", "feat", f) == {"resolved": 0}
    assert f.replies == [] and f.resolved == []
    assert audits(proj).count("review reply skipped") == 1 and audits(proj).count("review resolve skipped") == 1


# a human comment that quotes the marker is not the round (GitHub) ---------------------------------------------------

def test_a_review_that_quotes_the_marker_is_not_the_round(proj, tmp_path):
    gh = StatefulGh()
    gh.reviews.append({"id": 50, "body": "> <!-- review-uid:u1 -->\n\nplease explain", "comments": []})
    gh.reviews.append({"id": 51, "body": "see <!-- review-uid:u1 --> thanks", "comments": []})
    host = forge.GitHub(gh, cwd="/repo")
    assert host.find_posted(5, THREE, "u1", {}) is None
    review_post.post_round(proj, tmp_path, "p", "T-1", "u1", THREE, "feat", host)
    assert len(gh.reviews) == 3 and proj.execute("SELECT github_review_id FROM review_post").fetchone()[0] == 73


# nits ----------------------------------------------------------------------------------------------------------------

def test_a_resolve_failure_whose_audit_also_fails_does_not_leave_post_round(proj, tmp_path, monkeypatch):
    f = FakeForge()
    review_post.post_round(proj, tmp_path, "p", "T-1", "u1", CHANGES, "feat", f)

    def down(pr, ids):
        raise forge.ForgeError("HTTP 502")
    f.resolve_threads = down  # type: ignore[method-assign]
    fail_audit_once(monkeypatch, "review resolve failed")
    out = review_post.post_round(proj, tmp_path, "p", "T-1", "u2", APPROVE, "feat", f)
    assert out["outcome"] == "posted"


def test_the_migration_does_not_mark_a_partial_row_as_audited(tmp_path):
    import sqlite3

    from moshpit import db
    path = tmp_path / "old.db"
    db.init_db(path)
    c = sqlite3.connect(path)
    c.executescript("DROP TABLE review_post; CREATE TABLE review_post (project_id TEXT NOT NULL, review_uid TEXT PRIMARY KEY,"
                    " task_id TEXT NOT NULL, pr INTEGER NOT NULL, github_review_id INTEGER, comments TEXT NOT NULL DEFAULT '{}',"
                    " replied INTEGER NOT NULL DEFAULT 0, resolved INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);"
                    " INSERT INTO review_post (project_id, review_uid, task_id, pr, github_review_id, created_at)"
                    " VALUES ('p', 'whole', 'T', 1, 9, 't'), ('p', 'partial', 'T', 1, NULL, 't');"
                    " DELETE FROM schema_version; INSERT INTO schema_version VALUES (17);")
    c.commit()
    c.close()
    db.init_db(path)
    got = dict(sqlite3.connect(path).execute("SELECT review_uid, audited FROM review_post"))
    assert got == {"whole": 1, "partial": 0}
