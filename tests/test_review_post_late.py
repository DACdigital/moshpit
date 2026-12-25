"""A review round that could not be posted when the review ended is posted once later, and says which commit it is for.
Fake hosts only: nothing reaches a real one."""

import json
import subprocess

import pytest

from moshpit import audit, db, stops
from moshpit.integrations import forge, review_post
from tests.forge_helpers import scoped_github, scoped_gitlab
from tests.flow_env import commit_in
from tests.test_flow import GOOD_ADD, build_flow, build_one  # noqa: F401  (build_flow is a fixture)
from tests.test_forge_pr import FakeGh
from tests.test_open_pr import configure
from tests.test_push_caller import forge as pushing, needs_sandbox  # noqa: F401  (pushing is a fixture)
from tests.test_review_post import APPROVE, CHANGES, FakeForge, StatefulGh, proj  # noqa: F401  (proj is a fixture)
from tests.waiting import until

SHA = "ab12cd34" * 5


class Host(FakeForge):
    """`error`: what the post itself raises, once."""

    def __init__(self, error=None, **kw):
        super().__init__(**kw)
        self.error, self.tries = error, 0

    def post_review(self, *a, **kw):
        self.tries += 1
        error, self.error = self.error, None
        if error:
            raise error
        return super().post_review(*a, **kw)


@pytest.fixture
def late(proj, tmp_path):  # noqa: F811
    class Late:
        conn, data = proj, tmp_path / "data"

        def round(self, uid, review, host, commit=SHA):
            """A review of `commit` that ends now: stored, and posted on `host` as the flow does."""
            proj.execute("INSERT INTO review (project_id, uid, task_id, run_id, verdict, summary, findings, created_at)"
                         " VALUES ('p', ?, 'T-1', ?, ?, ?, ?, 'now')",
                         (uid, f"R-{uid}", review["verdict"], review["summary"], db.dumps(review["findings"])))
            audit.record(proj, "p", "started review", "task", "T-1", {"run": f"R-{uid}", **({"commit": commit} if commit else {})})
            proj.commit()
            return review_post.post_round(proj, self.data, "p", "T-1", uid, review, "feat", host)["outcome"]

        def later(self, host):
            review_post.post_late(proj, self.data, "p", "T-1", "feat", lambda: host)
            return [r["summary"] for _, r in host.posted] if host else None
    return Late()


def refused(status):
    return forge.ForgeError(f"gh api failed: (HTTP {status})", status)


def test_rounds_without_a_pull_request_are_posted_once_in_order_when_there_is_one(late):
    assert late.round("u1", CHANGES, Host(pr=None)) == late.round("u2", APPROVE, Host(pr=None)) == "no_pr"
    host = Host()
    assert late.later(Host(pr=None)) == []
    assert late.later(host) == ["Fix it.", "Good now."]
    assert late.later(host) == ["Fix it.", "Good now."]  # not again


@pytest.mark.parametrize(("error", "again"), [
    (refused(403), True), (refused(422), True), (refused(502), False), (forge.ForgeError("no status"), False),
    (subprocess.TimeoutExpired("gh", 60), False)], ids=["403", "422", "502", "no-status", "timeout"])
@pytest.mark.parametrize("when", ["first", "late"])
def test_only_a_post_the_host_refused_is_tried_again(late, error, again, when):
    host = Host(error=error)
    if when == "first":
        assert late.round("u1", CHANGES, host) == "failed"
    else:
        late.round("u1", CHANGES, Host(pr=None))
        assert late.later(host) == []
    assert late.later(host) == (["Fix it."] if again else [])
    assert host.tries == (2 if again else 1)


def test_a_failure_before_the_post_is_tried_again(late):
    class Down(Host):
        def find_pr(self, branch):
            raise subprocess.TimeoutExpired("gh", 60)
    assert late.round("u1", CHANGES, Down()) == "failed"
    assert late.later(Host()) == ["Fix it."]


def test_a_late_post_that_the_server_did_not_survive_is_not_repeated(late):
    class Dies(Host):
        def post_review(self, *a, **kw):
            super().post_review(*a, **kw)
            raise KeyboardInterrupt  # the process ends after GitHub took the post and before moshpit noted it
    late.round("u1", CHANGES, Host(pr=None))
    with pytest.raises(KeyboardInterrupt):
        late.later(Dies())
    assert late.later(Host()) == []


def test_a_round_that_was_posted_but_not_stored_is_not_posted_again(late, monkeypatch):
    late.conn.execute("CREATE TRIGGER no_row BEFORE INSERT ON review_post BEGIN SELECT RAISE(ABORT, 'disk'); END")
    assert late.round("u1", CHANGES, Host()) == "failed"
    late.conn.execute("DROP TRIGGER no_row")
    assert late.later(Host()) == []


def test_a_round_skipped_for_another_reason_is_never_posted_later(late):
    late.data.mkdir()
    cfg = late.data / "integrations.yaml"
    secret = {**CHANGES, "summary": "gh" + "p_" + "Fake0" * 8}
    assert late.round("no-host", CHANGES, None) == "no_forge"
    assert late.round("secret", secret, Host()) == "credential"
    assert late.round("commit-not-known", CHANGES, Host(pr=None), commit=None) == "no_pr"
    cfg.write_text("p: {review_posting: {enabled: false}}\n")
    assert late.round("off", CHANGES, Host()) == "disabled"
    cfg.write_text("p: {review_posting: {enabled: maybe}}\n")
    assert late.round("bad-config", CHANGES, Host()) == "invalid_config"
    cfg.unlink()
    assert late.later(Host()) == []


STOPS = {"kill": lambda c: stops.stop(c, "p", stops.PROJECT), "task": lambda c: stops.stop_work(c, "p", "T-1"),
         "off": None, "no-host": None}


@pytest.mark.parametrize("why", STOPS)
def test_nothing_is_tried_while_posting_is_off_or_stopped(late, why, data_dir):
    late.round("u1", CHANGES, Host(pr=None))
    host = None if why == "no-host" else Host()
    if why == "off":
        (data_dir / "integrations.yaml").write_text("p: {review_posting: {enabled: false}}\n")
    elif STOPS[why]:
        STOPS[why](late.conn)
        late.conn.commit()
    rows = late.conn.execute("SELECT COUNT(*) FROM audit_event").fetchone()[0]
    assert not late.later(host) and not (host and host.tries)
    assert late.conn.execute("SELECT COUNT(*) FROM audit_event").fetchone()[0] == rows
    (data_dir / "integrations.yaml").unlink(missing_ok=True)
    stops.lift(late.conn, "p")
    stops.lift_work(late.conn, "p", "T-1")
    assert late.later(Host()) == ["Fix it."]


def test_a_stop_between_two_calls_leaves_the_round_for_later(late):
    late.round("u1", CHANGES, Host(pr=None))
    assert late.later(Host(error=forge.Stopped())) == []
    assert late.later(Host()) == ["Fix it."]


def test_github_gets_the_reviewed_commit_and_a_text_that_covers_no_newer_one(late):
    approve = {**APPROVE, "findings": [{"severity": "nit", "file": "a.py", "line": 2, "text": "Rename it."}]}
    late.round("u1", approve, Host(pr=None))
    gh = StatefulGh()
    late.later_host = scoped_github(gh)
    review_post.post_late(late.conn, late.data, "p", "T-1", "feat", lambda: late.later_host)
    [sent] = gh.reviews
    assert sent["commit_id"] == SHA  # without it GitHub shows the review on the newest commit
    first, second = sent["body"].splitlines()[:2]
    assert first == "Verdict for commit ab12cd34ab12 only: approved"
    assert second == "This review was posted later. It does not cover any newer commit."
    assert sent["comments"] == [] and "`a.py:2` Rename it." in sent["body"]  # its line can be another one by now


def test_gitlab_gets_the_same_text_in_one_note():
    sent = []

    def glab(argv, stdin=None, cwd=None, env=None):
        if stdin:
            sent.append((argv, json.loads(stdin)["body"]))
        return subprocess.CompletedProcess(argv, 0, '{"id": 9}' if stdin else "[]", "")
    scoped_gitlab(glab).post_review(5, {**CHANGES, "late": SHA}, "u1")
    [(argv, body)] = sent
    assert any(a.endswith("/notes") for a in argv) and "`a.py:3` Bad." in body
    assert body.startswith("Verdict for commit ab12cd34ab12 only: changes requested\nThis review was posted later.")


def test_a_late_approval_does_not_resolve_the_threads_of_a_newer_round(late):
    host = Host()
    late.round("u1", APPROVE, Host(pr=None))
    late.round("u2", CHANGES, host)
    assert late.later(host) == ["Fix it.", "Good now."] and host.resolved == []


def test_a_new_round_takes_the_waiting_one_along_and_in_front(build_flow):  # noqa: F811
    """Also where a person pushes and opens the pull request: moshpit does not see that, the next review does."""
    f, host, rounds = build_flow, Host(pr=None), []
    f.c.app.state.flow.forge_for = lambda project, task: host

    def skipped():
        return f.sql("SELECT 1 FROM audit_event WHERE action = 'review not posted'")

    async def reviewer(client, text, tools):
        rounds.append(text)
        await tools.review_report(*(("changes", "one", CHANGES["findings"]) if len(rounds) == 1 else ("approve", "two", [])))

    async def backend(client, text, tools):
        if rounds:
            until(skipped, "round one was not posted")
            host.pr = 5
        commit_in(client.options.cwd, {"add.py": GOOD_ADD + "\n" * len(rounds)}, f"try {len(rounds)}")
        await tools.done("ready", [])
    f.script.on.update({"reviewer": reviewer, "backend-dev": backend})
    ids = f.plan_and_approve_specs()
    f.until(lambda: f.task(ids[0])["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: len(host.posted) == 2, "both rounds are posted")
    [(_, one), (_, two)] = host.posted
    assert (one["summary"], two["summary"]) == ("one", "two") and "late" not in two
    assert f"Commit {one['late']} " in rounds[0]  # the commit that the reviewer was told to read


@needs_sandbox
def test_the_push_that_opens_the_pull_request_posts_the_waiting_round(pushing):  # noqa: F811
    f, gh, reviews = pushing.f, FakeGh(), StatefulGh()

    def runner(argv, stdin=None, **kw):
        line = " ".join(argv)
        if "/pulls/7/" in line:
            return reviews([a.replace("/pulls/7/", "/pulls/5/") for a in argv], stdin)
        if "--method POST" in line:  # the pull request is created after the review tried to post
            until(lambda: f.sql("SELECT 1 FROM audit_event WHERE action = 'review not posted'"), "the review ended")
        return gh(argv, stdin=stdin, **kw)
    f.c.app.state.flow.pr_runner = runner
    configure(pushing.data, "demo", pushing.key)
    f.ok(f.c.put("/v1/projects/demo/autonomy", json={"autonomy": "autonomous"}))
    tid = build_one(f)[0]
    f.until(lambda: reviews.reviews, "the round is posted")
    f.until(lambda: not f.c.app.state.flow.background, "the steps are over")
    assert [r["commit_id"] for r in reviews.reviews] == [pushing.head(tid)]
