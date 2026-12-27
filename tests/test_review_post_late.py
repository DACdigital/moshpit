"""The newest review round of a task that could not be posted when the review ended is posted once later, and says which commit it is for.
Fake hosts only: nothing reaches a real one."""

import json
import subprocess
from datetime import datetime, timedelta

import pytest

from moshpit import audit, db, stops
from moshpit.integrations import config, forge, review_post
from tests.forge_helpers import scoped_github, scoped_gitlab
from tests.flow_env import commit_in
from tests.test_flow import GOOD_ADD, build_flow, build_one  # noqa: F401  (build_flow is a fixture)
from tests.test_forge_pr import FakeGh
from tests.test_open_pr import configure
from tests.test_post_guard import task
from tests.test_push_caller import forge as pushing, needs_sandbox  # noqa: F401  (pushing is a fixture)
from tests.test_review_post import APPROVE, CHANGES, FakeForge, StatefulGh, proj  # noqa: F401  (proj is a fixture)
from tests.waiting import until

SHA = "ab12cd34" * 5
LATER = 4000  # seconds: longer than any wait between two tries


class Host(FakeForge):
    """`error`: what the post itself raises, once. `down`: what every search for the pull request raises."""

    def __init__(self, error=None, down=None, **kw):
        super().__init__(**kw)
        self.error, self.down, self.tries = error, down, 0

    def find_pr(self, branch):
        if self.down:
            raise self.down
        return self.pr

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
        task(proj)

        def round(self, uid, review, host, commit=SHA):
            """A review of `commit` that ends now: stored, and posted on `host` as the flow does."""
            proj.execute("INSERT INTO review (project_id, uid, task_id, run_id, verdict, summary, findings, created_at)"
                         " VALUES ('p', ?, 'T-1', ?, ?, ?, ?, ?)",
                         (uid, f"R-{uid}", review["verdict"], review["summary"], db.dumps(review["findings"]), db.now()))
            audit.record(proj, "p", "started review", "task", "T-1", {"run": f"R-{uid}", **({"commit": commit} if commit else {})})
            proj.commit()
            if host == "cut off":  # moshpit ended before it noted anything of the post
                return None
            review_post.drop_replaced(proj, "p", "T-1")
            return review_post.post_round(proj, self.data, "p", "T-1", uid, review, "feat", host)["outcome"]

        def later(self, host, after=0):
            """The late step, `after` seconds from now."""
            now = datetime.fromisoformat(db.now()) + timedelta(seconds=after)
            review_post.post_late(proj, self.data, "p", "T-1", lambda: host, now)
            return [r["summary"] for _, r in getattr(host, "posted", [])]

        def page(self, days=0):
            now = datetime.fromisoformat(db.now()) + timedelta(days=days)
            return [n["text"] for n in review_post.not_posted(proj, "p", now)]

        def ends(self, uid):
            """How each try of the round ended."""
            return [d["outcome"] for r in proj.execute("SELECT detail FROM audit_event WHERE action = 'review not posted' ORDER BY id")
                    if (d := json.loads(r["detail"]))["review"] == uid]

        def not_posted(self):
            return len(self.ends("u1"))
    return Late()


def copy_row(conn, table, **new):
    """One more row like the first one of the table, with `new` in it."""
    row = {**dict(conn.execute(f"SELECT * FROM {table} LIMIT 1").fetchone()), **new}
    conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))


def copy_project(conn, pid):
    """Project `pid` with the first task and the first review."""
    copy_row(conn, "project", id=pid, uid=f"{pid}-uid")
    copy_row(conn, "task", project_id=pid, uid=f"{pid}-task")
    copy_row(conn, "review", project_id=pid, uid=f"{pid}-review")


def answer(status, text=""):
    return forge.ForgeError(f"gh api failed: {text} (HTTP {status})", status)


def test_a_round_without_a_pull_request_is_posted_once_when_there_is_one(late):
    assert late.round("u1", CHANGES, Host(pr=None)) == "no_pr"
    host = Host()
    assert late.later(Host(pr=None)) == [] and late.not_posted() == 2
    assert late.later(host) == late.later(host, LATER) == ["Fix it."]  # once


OLDER = {"no-pr": {"pr": None}, "failed": {"down": answer(502)}, "stopped": {"error": forge.Stopped()}, "cut-off": None}


@pytest.mark.parametrize("newer", [{"pr": None}, {"down": answer(502)}, None, {}], ids=["no-pr", "failed", "cut-off", "posted"])
@pytest.mark.parametrize("older", OLDER.values(), ids=OLDER)
def test_only_the_newest_review_goes_out_and_an_older_one_is_dropped(late, older, newer):
    late.round("u1", CHANGES, Host(**older) if older else "cut off")
    late.round("u2", APPROVE, "cut off" if newer is None else Host(**newer))
    host = Host()
    assert late.later(host, LATER) == late.later(host, LATER) == ([] if newer == {} else ["Good now."])
    assert late.ends("u1")[-1:] == ["replaced"] and late.ends("u1").count("replaced") == 1 and late.page() == []


def test_a_posted_round_whose_note_was_lost_is_posted_all_the_same(late):
    late.conn.execute("CREATE TRIGGER no_note BEFORE INSERT ON audit_event WHEN NEW.action = 'posted review'"
                      " BEGIN SELECT RAISE(ABORT, 'disk'); END")
    host = Host()
    assert late.round("u1", CHANGES, host) == "posted"
    assert late.later(host, LATER) == ["Fix it."] and late.round("u2", APPROVE, host) == "posted"
    assert late.ends("u1") == []  # not tried again, not dropped


GONE = {"cancelled": "UPDATE task SET status = 'cancelled'", "deleted": "DELETE FROM task"}


@pytest.mark.parametrize("sql", GONE.values(), ids=GONE)
def test_a_task_that_is_cancelled_or_gone_gets_no_late_post(late, sql):
    late.round("u1", CHANGES, Host(error=answer(502)))
    late.conn.execute(sql)
    host = Host()
    assert late.later(host, LATER) == [] and late.not_posted() == 1


def test_a_task_that_is_done_still_gets_its_last_review(late):
    late.round("u1", APPROVE, Host(error=answer(502)))
    late.conn.execute("UPDATE task SET status = 'done'")
    assert review_post.to_retry(late.conn, datetime.fromisoformat(db.now()) + timedelta(seconds=LATER)) == [("p", "T-1")]
    assert late.later(Host(), LATER) == ["Good now."]


def test_a_stop_uses_up_no_try(late):
    assert late.round("u1", CHANGES, Host(error=forge.Stopped())) == "held"
    for _ in range(4):
        late.later(Host(error=forge.Stopped()), LATER)
    late.later(Host(down=answer(502)), LATER)
    late.later(Host(down=answer(502)), LATER)
    assert late.page() == [] and late.later(Host(), LATER) == ["Fix it."]  # the third try


PASSES = {"502": answer(502), "408": answer(408), "429": answer(429), "rate-limit": answer(403, "secondary rate limit"),
          "no-status": forge.ForgeError("no status"), "timeout": subprocess.TimeoutExpired("gh", 60)}


@pytest.mark.parametrize("error", PASSES.values(), ids=PASSES)
def test_a_failure_that_can_pass_is_tried_three_times_and_then_told_once(late, error):
    host = Host(down=error)
    assert late.round("u1", CHANGES, host) == "failed" and late.not_posted() == 1
    late.later(host, 200)
    assert late.not_posted() == 1  # too early: GitHub can still be taking the first post
    late.later(host, 400)
    late.later(host, 3000)
    assert late.not_posted() == 2 and late.page() == []  # the second wait is longer
    for _ in range(3):
        late.later(host, LATER)
    assert late.not_posted() == 3 and late.later(Host(), LATER) == []
    assert late.page() == ["The review was not posted: it failed 3 times. You can read the review in moshpit."]


def test_a_failure_that_passed_is_posted_once(late):
    late.round("u1", CHANGES, Host(error=answer(502)))
    host = Host()
    assert late.later(host, LATER) == late.later(host, LATER) == ["Fix it."] and late.page() == []


@pytest.mark.parametrize("status", [401, 403, 422])
def test_a_refusal_is_not_tried_again_and_told(late, status):
    late.round("u1", CHANGES, Host(error=answer(status)))
    assert late.later(Host(), LATER) == []
    assert late.page() == [f"The review was not posted: the host refused it (HTTP {status}). You can read the review in moshpit."]


class Lossy(StatefulGh):
    """GitHub takes the review, and the answer is lost. `look`: what the next searches for it give."""

    def __init__(self, *look, lose=TimeoutError):
        super().__init__()
        self.look, self.lose, self.posts = list(look), lose, 0

    def __call__(self, argv, stdin=None, **kw):
        out = super().__call__(argv, stdin, **kw)
        if "--method" in argv:
            self.posts += 1
            raise self.lose
        if self.posts and argv[2].endswith("/pulls/5/reviews") and self.look:
            return subprocess.CompletedProcess(argv, *self.look.pop(0))
        return out


@pytest.mark.parametrize("look", [[], [(1, "", "HTTP 502")], [(0, "", "")]], ids=["seen", "look-fails", "look-is-empty"])
def test_a_post_whose_answer_was_lost_is_found_and_not_posted_again(late, look):
    gh = Lossy(*look)
    assert late.round("u1", CHANGES, scoped_github(gh)) == "failed"
    for _ in range(3):
        late.later(scoped_github(gh), LATER)
    assert gh.posts == len(gh.reviews) == 1 and late.page() == []
    row = late.conn.execute("SELECT * FROM review_post").fetchone()
    assert row["github_review_id"] == 71 and json.loads(row["comments"]) == {"0": 671}  # its comment gets its reply


def test_a_late_post_that_the_server_did_not_survive_is_looked_for_first(late):
    gh = Lossy(lose=KeyboardInterrupt)  # the process ends after GitHub took the post and before moshpit noted it
    late.round("u1", CHANGES, Host(pr=None))
    with pytest.raises(KeyboardInterrupt):
        late.later(scoped_github(gh))
    late.later(scoped_github(gh))
    assert late.conn.execute("SELECT 1 FROM review_post").fetchone() is None  # too early to look
    late.later(scoped_github(gh), LATER)
    assert gh.posts == 1 and late.conn.execute("SELECT 1 FROM review_post").fetchone()


def test_a_late_post_is_noted_for_good_before_the_host_is_asked(late):
    """A row that is not committed is lost with the process, and holds the write lock while the host answers."""
    seen, path = [], late.conn.execute("PRAGMA database_list").fetchone()["file"]

    class Watched(Host):
        def look(self):
            other = db.connect(path)
            seen.append((late.conn.in_transaction, other.execute(
                "SELECT COUNT(*) FROM audit_event WHERE action = 'posting review later'").fetchone()[0]))
            other.close()

        def find_pr(self, *a):
            self.look()
            return super().find_pr(*a)

        def find_posted(self, *a):
            self.look()
            return super().find_posted(*a)

        def post_review(self, *a, **kw):
            self.look()
            return super().post_review(*a, **kw)
    late.round("u1", CHANGES, Host(pr=None))
    assert late.later(Watched()) == ["Fix it."] and seen == [(False, 1)] * 3


def test_a_first_post_that_the_server_did_not_survive_is_looked_for_and_posted(late):
    late.round("u1", CHANGES, "cut off")
    host = Host()
    assert late.later(host, 200) == [] and late.later(host, 400) == late.later(host, LATER) == ["Fix it."]
    late.round("u2", APPROVE, "cut off")
    down = Host(down=answer(502))
    for _ in range(4):
        late.later(down, LATER)
    assert late.ends("u2") == ["failed"] * 3 and "it failed 3 times" in late.page()[0]  # the cut-off one counts


def test_a_late_round_makes_no_call_it_does_not_need(late):
    late.round("u1", CHANGES, Host(pr=None))
    calls = []

    def gh(argv, stdin=None, **kw):
        calls.append(argv[2].rsplit("/", 1)[-1] + (" POST" if stdin else ""))
        no = subprocess.CompletedProcess(argv, 1, "", "HTTP 422")
        return no if stdin else subprocess.CompletedProcess(argv, 0, '[{"number": 5}]' if argv[1] == "pr" else "[[]]", "")
    late.later(scoped_github(gh))
    assert calls == ["list", "reviews", "reviews POST"]  # no list of files, and the same text is not sent twice


@pytest.mark.parametrize("wrong", ["false", "off", "[]", "{enabled: 1}", "{enable: false}"])
def test_a_wrong_form_of_the_switch_stops_nothing_once_it_is_repaired(late, wrong):
    late.round("u1", CHANGES, Host())
    cfg = config.data_dir_of(late.conn) / "integrations.yaml"
    cfg.write_text(f"p: {{review_posting: {wrong}}}\n")
    assert review_post.reply_fixed(late.conn, "p", "T-1", SHA, "feat", Host()) == {"replied": 0}
    [row] = late.conn.execute("SELECT detail FROM audit_event WHERE action = 'review not posted'")
    assert json.loads(row["detail"]).keys() == {"outcome", "error"}  # the row names no review
    assert late.page() == []
    cfg.unlink()
    assert late.round("u2", APPROVE, Host(error=answer(502))) == "failed"
    assert review_post.to_retry(late.conn, datetime.fromisoformat(db.now()) + timedelta(seconds=LATER)) == [("p", "T-1")]
    assert late.later(Host(), LATER) == ["Good now."] and late.page() == []


def test_a_project_whose_audit_log_cannot_be_read_does_not_stop_the_retries_of_another(late):
    late.round("u1", CHANGES, Host(error=answer(502)))
    copy_project(late.conn, "a")
    late.conn.execute("INSERT INTO audit_event (uid, project_id, ts, actor_type, actor_id, action, object_type, object_id, detail, created_at)"
                      " VALUES ('bad', 'a', ?, 'moshpit', 'moshpit', 'review not posted', 'task', 'T-1', '{', ?)", (db.now(), db.now()))
    assert review_post.to_retry(late.conn, datetime.fromisoformat(db.now()) + timedelta(seconds=LATER)) == [("p", "T-1")]


def test_two_projects_with_the_same_task_id_do_not_mix(late):
    late.round("u1", CHANGES, Host(error=answer(403)))
    copy_project(late.conn, "a")
    assert len(late.page()) == 1 and review_post.not_posted(late.conn, "a") == []
    later = datetime.fromisoformat(db.now()) + timedelta(seconds=LATER)
    assert review_post.to_retry(late.conn, later) == []  # the commit is known for the run of the other project only


@pytest.mark.parametrize("why", ["refused", "three times", "credential"])
def test_the_page_tells_of_a_done_task_too_but_not_for_ever(late, why):
    if why == "credential":
        late.round("u1", {**APPROVE, "summary": "gh" + "p_" + "Fake0" * 8}, Host())
    else:
        late.round("u1", APPROVE, Host(error=answer(403 if why == "refused" else 502)))
    late.conn.execute("UPDATE task SET status = 'done'")
    if why == "three times":
        assert late.page() == []
        for _ in range(2):
            late.later(Host(error=answer(502)), LATER)
    assert len(late.page()) == len(late.page(days=6)) == 1 and late.page(days=8) == []
    late.conn.execute("UPDATE task SET status = 'review'")
    assert len(late.page(days=8)) == 1  # work goes on: it stays
    late.conn.execute("UPDATE task SET status = 'cancelled'")
    assert late.page() == []


def test_a_stop_after_the_post_leaves_no_note_that_it_was_not_posted(late):
    late.round("u1", CHANGES, Host())
    stops.stop(late.conn, "p", stops.PROJECT)
    late.conn.commit()
    assert review_post.post_round(late.conn, late.data, "p", "T-1", "u1", CHANGES, "feat", Host()) == {"outcome": "held"}
    assert late.ends("u1") == []


def test_the_page_reads_the_audit_log_once_however_many_tasks_there_are(late):
    late.round("u1", CHANGES, Host(error=answer(403)))
    for i in range(2, 6):
        copy_row(late.conn, "task", id=f"T-{i}", uid=f"t{i}", branch=f"b{i}")
    late.conn.commit()
    reads = []
    late.conn.set_trace_callback(lambda sql: reads.append(sql) if "FROM audit_event" in sql else None)
    assert len(late.page()) == 1 and len(reads) == 1


def test_the_page_speaks_of_the_newest_round(late):
    late.round("u1", CHANGES, "cut off")
    late.round("u2", {**APPROVE, "summary": "gh" + "p_" + "Fake0" * 8}, Host())
    review_post.drop_replaced(late.conn, "p", "T-1")
    assert late.later(Host(), LATER) == [] and "has a credential" in late.page()[0]


def test_moshpit_that_ends_in_each_try_stops_after_three(late):
    late.round("u1", CHANGES, Host(pr=None))
    for _ in range(3):
        with pytest.raises(KeyboardInterrupt):
            late.later(Host(down=KeyboardInterrupt()), LATER)
    assert late.later(Host(), LATER) == [] and "it failed 3 times" in late.page()[0]


def test_a_round_that_was_posted_but_not_stored_is_found(late):
    gh = StatefulGh()
    late.conn.execute("CREATE TRIGGER no_row BEFORE INSERT ON review_post BEGIN SELECT RAISE(ABORT, 'disk'); END")
    assert late.round("u1", CHANGES, scoped_github(gh)) == "failed"
    late.conn.execute("DROP TRIGGER no_row")
    late.later(scoped_github(gh), LATER)
    assert len(gh.reviews) == 1 and late.conn.execute("SELECT 1 FROM review_post").fetchone()


def test_no_other_round_is_ever_posted_later(late):
    late.data.mkdir()
    cfg = late.data / "integrations.yaml"
    secret = {**CHANGES, "summary": "gh" + "p_" + "Fake0" * 8}
    host = Host()
    assert late.round("no-host", CHANGES, None) == "no_forge" and late.later(host, LATER) == []
    assert late.round("secret", secret, Host()) == "credential" and late.later(host, LATER) == []
    assert late.round("commit-not-known", CHANGES, Host(pr=None), commit=None) == "no_pr" and late.later(host, LATER) == []
    cfg.write_text("p: {review_posting: {enabled: false}}\n")
    assert late.round("off", CHANGES, Host()) == "disabled"
    cfg.unlink()
    assert late.later(host, LATER) == []
    cfg.write_text("p: {review_posting: {enabled: maybe}}\n")
    assert late.round("bad-config", CHANGES, Host()) == "invalid_config"
    cfg.unlink()
    assert late.later(host, LATER) == []


STOPS = {"kill": lambda c: stops.stop(c, "p", stops.PROJECT), "task": lambda c: stops.stop_work(c, "p", "T-1"),
         "off": None, "no-host": None}


@pytest.mark.parametrize("why", STOPS)
@pytest.mark.parametrize("first", [{"pr": None}, {"error": answer(502)}], ids=["no-pr", "failed"])
def test_nothing_is_tried_while_posting_is_off_or_stopped(late, why, first):
    late.round("u1", CHANGES, Host(**first))
    host = None if why == "no-host" else Host()
    if why == "off":
        (late.data / "integrations.yaml").write_text("p: {review_posting: {enabled: false}}\n")
    elif STOPS[why]:
        STOPS[why](late.conn)
        late.conn.commit()
    rows = late.conn.execute("SELECT COUNT(*) FROM audit_event").fetchone()[0]
    assert not late.later(host, LATER) and not (host and host.tries)
    assert late.conn.execute("SELECT COUNT(*) FROM audit_event").fetchone()[0] == rows
    (late.data / "integrations.yaml").unlink(missing_ok=True)
    stops.lift(late.conn, "p")
    stops.lift_work(late.conn, "p", "T-1")
    assert late.later(Host(), LATER) == ["Fix it."]


def test_a_stop_between_two_calls_leaves_the_round_for_later(late):
    late.round("u1", CHANGES, Host(pr=None))
    now = datetime.fromisoformat(db.now())
    assert review_post.to_retry(late.conn, now) == []  # only a push can bring its pull request
    assert late.later(Host(error=forge.Stopped())) == []
    assert review_post.to_retry(late.conn, now) == [("p", "T-1")]
    assert late.later(Host()) == ["Fix it."]


@pytest.mark.parametrize("first", [{"pr": None}, {"error": answer(502)}], ids=["no-pr", "failed"])
def test_github_gets_the_reviewed_commit_and_a_text_that_covers_no_newer_one(late, first):
    approve = {**APPROVE, "findings": [{"severity": "nit", "file": "a.py", "line": 2, "text": "Rename it."}]}
    late.round("u1", approve, Host(**first))
    gh = StatefulGh()
    late.later(scoped_github(gh), LATER)
    [sent] = gh.reviews
    assert sent["commit_id"] == SHA  # without it GitHub shows the review on the newest commit
    first, second = sent["body"].splitlines()[:2]
    assert first == "Verdict for commit ab12cd34ab12 only: approved"
    assert second == "This review was posted later. It does not cover any newer commit."
    assert sent["comments"] == [] and "`a.py:2` Rename it." in sent["body"]  # its line can be another one by now


def test_a_late_approval_resolves_the_threads_of_the_rounds_before_it(late):
    host = Host()
    late.round("u0", CHANGES, host)
    late.round("u1", APPROVE, Host(pr=None))
    assert late.later(host) == ["Fix it.", "Good now."] and host.resolved == [(5, [501])]


def test_a_new_round_goes_out_and_the_waiting_one_before_it_is_dropped(build_flow):  # noqa: F811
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
    f.until(lambda: host.posted, "round two is posted")
    f.until(lambda: not f.c.app.state.flow.background, "the steps are over")
    [(_, two)] = host.posted
    assert two["summary"] == "two" and "late" not in two
    ends = [json.loads(r["detail"])["outcome"] for r in f.sql("SELECT detail FROM audit_event WHERE action = 'review not posted' ORDER BY id")]
    assert ends == ["no_pr", "replaced"]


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


@pytest.mark.parametrize("by", ["start", "tick"])
def test_the_last_review_whose_post_failed_is_tried_again_with_no_push_or_review_after_it(build_flow, by):  # noqa: F811
    f, host = build_flow, Host(error=answer(502))
    flow = f.c.app.state.flow
    flow.forge_for = lambda project, task: host

    async def reviewer(client, text, tools):
        await tools.review_report("approve", "last", [])
    f.script.on["reviewer"] = reviewer
    build_one(f)
    f.until(lambda: f.sql("SELECT 1 FROM audit_event WHERE action = 'review not posted'"), "the post failed")
    f.until(lambda: not flow.background, "the steps are over")
    real, seen = flow.retry_posts, []

    async def an_hour_later():  # the clock of the step; who calls it is what this test is about
        seen.append(1)
        await real(datetime.fromisoformat(db.now()) + timedelta(seconds=LATER))
    f.c.portal.call(real)
    f.until(lambda: not flow.background, "the steps are over")
    assert host.posted == []  # not due yet
    flow.retry_posts = an_hour_later
    if by == "start":
        f.c.portal.call(flow.start_queue_at_boot)
    else:
        flow.dispatcher.tick_s = 0.01
        f.c.portal.call(flow.dispatcher.start)
    f.until(lambda: host.posted, "the round is posted")
    f.c.portal.call(flow.dispatcher.stop)
    f.until(lambda: not flow.background, "the steps are over")
    [(_, sent)] = host.posted
    assert sent["summary"] == "last" and len(sent["late"]) == 40 and seen


def test_an_empty_answer_of_gitlab_is_not_a_no():
    host = scoped_gitlab(lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", ""))
    with pytest.raises(forge.ForgeError):
        host.find_posted(5, CHANGES, "u1", {})
