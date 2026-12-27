"""What leaves for a git host as text is checked for credentials, and nothing leaves while a person's stop holds. The
hosts are fake; keys are FAKE and built from parts."""

import json
import subprocess
from types import SimpleNamespace

import pytest

from moshpit import stops
from moshpit.integrations import forge, review_post
from tests.conftest import run_git
from tests.forge_helpers import scoped_github, scoped_gitlab, write_token
from tests.test_flow import build_flow, build_one  # noqa: F401  (build_flow is a fixture)
from tests.test_gitlab import FakeGlab
from tests.test_open_pr import FORGE, configure
from tests.test_review_post import APPROVE, FakeForge, StatefulGh, proj  # noqa: F401  (proj is a fixture)

KEY = "gh" + "p_" + "Fake0" * 8
ZWJ = "\u200d"
CLEAN = {"verdict": "changes", "summary": "Fix it.", "findings": [
    {"severity": "blocking", "file": "a.py", "line": 2, "text": "Bad."},
    {"severity": "nit", "file": None, "line": None, "text": "Name."}]}


def with_key(where):
    r = json.loads(json.dumps(CLEAN))
    if where == "summary":
        r["summary"] = f"see {KEY}"
    else:
        r["findings"][int(where)]["text"] = f"see {KEY}"
    return r


# ---------------------------------------------------------------- the one place all calls go through


PAYLOADS = {
    "title": {"title": KEY, "body": "x"}, "body": {"title": "x", "body": f"a\n{KEY}\nb"},
    "inline comment": {"body": "x", "comments": [{"path": "a.py", "body": f"use {KEY}"}]},
    "a path": {"body": "x", "comments": [{"path": f"{KEY}/a.py", "body": "x"}]},
    "a new field": {"body": "x", "later": {"deep": [KEY]}},
    "a key with an invisible character": {"body": KEY[:9] + ZWJ + KEY[9:]},
    "a letter and an invisible character before the key": {"body": "a" + ZWJ + KEY},
    "invisible characters before and inside the key": {"body": "a" + ZWJ + KEY[:9] + ZWJ + KEY[9:]},
    "a key with an invisible character before what looks like a second one": {
        "body": KEY[:29] + ZWJ + KEY[:9]},
    "invisible characters before the key and inside its start": {"body": "b" + ZWJ + "a" + ZWJ + KEY[:2] + ZWJ + KEY[2:]},
}


@pytest.mark.parametrize("tool", ["gh", "glab"])
@pytest.mark.parametrize("payload", PAYLOADS.values(), ids=PAYLOADS)
def test_no_call_starts_with_a_credential_in_its_text(tmp_path, tool, payload):
    with pytest.raises(forge.CredentialFound) as e:
        forge.run_tool(lambda *a, **k: pytest.fail("called"), tool, ["api", "x", "--input", "-"], stdin=json.dumps(payload),
                       token="FAKE", data_dir=tmp_path)
    assert KEY[:12] not in str(e.value) and "GitHub token" in str(e.value)


@pytest.mark.parametrize("text", ["Fixed in " + "a1" * 20, f"a{ZWJ}b ri{ZWJ}sk-learn", "xx" + KEY[:9] + ZWJ + KEY[9:]],
                         ids=["a commit id", "a word", "a key shape inside a word"])
def test_a_text_without_a_credential_is_sent(tmp_path, text):
    ran = []
    forge.run_tool(lambda *a, **k: ran.append(1), "gh", ["api", "x", "--input", "-"],
                   stdin=json.dumps({"body": text}), token="FAKE", data_dir=tmp_path)
    assert ran == [1]


@pytest.mark.parametrize("host", [scoped_github, scoped_gitlab])
def test_a_reply_with_a_credential_is_not_sent(host):
    posts = []

    def run(argv, stdin=None, **k):
        posts.extend([stdin] if stdin else [])
        return subprocess.CompletedProcess(argv, 0, json.dumps([{"id": "d1", "notes": [{"id": 9}]}]), "")
    with pytest.raises(forge.CredentialFound):
        host(run).reply(5, 9, f"Fixed with {KEY}")
    assert posts == []


# ---------------------------------------------------------------- a review round


def hosts(name):
    """(host, how many posts it got)"""
    if name == "github":
        gh = StatefulGh()
        return scoped_github(gh), lambda: len(gh.reviews)
    lab = FakeGlab(diff_pages=[[{"old_path": "a.py", "new_path": "a.py", "diff": "@@ -1,3 +1,4 @@\n a\n+b\n c\n d\n"}]])
    return scoped_gitlab(lab), lambda: sum(1 for method, _, _ in lab.calls if method == "POST")


def task(conn):
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("INSERT INTO task (project_id, id, uid, phase_id, title, description, status, branch, created_by,"
                 " created_at) VALUES ('p', 'T-1', 'tu', 'PH', 'Add login', 'd', 'review', 'task/T-1', 'm', 't')")
    conn.commit()


@pytest.mark.parametrize("name", ["github", "gitlab"])
@pytest.mark.parametrize("where", ["summary", "0", "1"])
def test_a_round_with_a_credential_is_kept_and_named_but_no_part_is_posted(proj, tmp_path, name, where):  # noqa: F811
    task(proj)
    host, posts = hosts(name)
    out = review_post.post_round(proj, tmp_path, "p", "T-1", "u1", with_key(where), "task/T-1", host)
    assert out["outcome"] == "credential" and posts() == 0
    assert forge.load_review(forge.review_path(tmp_path, "p", "T-1", "u1")) == with_key(where)  # not lost
    [note] = review_post.not_posted(proj, "p")
    assert (note["id"], note["title"]) == ("T-1", "Add login") and "GitHub token" in note["text"]
    told = json.dumps([dict(r) for r in proj.execute("SELECT * FROM audit_event")]) + json.dumps([out, note])
    assert KEY not in told
    assert review_post.post_round(proj, tmp_path, "p", "T-1", "u2", CLEAN, "task/T-1", host)["outcome"] == "posted"
    assert posts() > 0 and review_post.not_posted(proj, "p") == []


# ---------------------------------------------------------------- a stop


HOLDS = {
    "kill": (lambda c, pid="p", tid="T-1": stops.stop(c, pid, stops.PROJECT), lambda c, pid="p", tid="T-1": stops.lift(c, pid)),
    "task stopped": (lambda c, pid="p", tid="T-1": stops.stop_work(c, pid, tid),
                     lambda c, pid="p", tid="T-1": stops.lift_work(c, pid, tid)),
    "paused": (lambda c, pid="p", tid="T-1": c.execute("INSERT INTO dispatch_state (project_id, paused_at) VALUES (?, 't')",
                                                       (pid,)),
               lambda c, pid="p", tid="T-1": c.execute("DELETE FROM dispatch_state")),
}


@pytest.mark.parametrize(("hold", "lift"), HOLDS.values(), ids=HOLDS)
def test_while_a_stop_holds_nothing_is_posted_answered_or_resolved(proj, tmp_path, hold, lift):  # noqa: F811
    host = FakeForge()

    def post(uid, review):
        return review_post.post_round(proj, tmp_path, "p", "T-1", uid, review, "task/T-1", host)["outcome"]

    def reply():
        return review_post.reply_fixed(proj, "p", "T-1", "abc", "task/T-1", host).get("held", False)
    assert post("u1", CLEAN) == "posted"
    hold(proj)
    proj.commit()
    host.find_pr = lambda b: pytest.fail("the host was asked")
    assert post("u2", APPROVE) == "held" and reply() is True
    assert post("u1", APPROVE) == "held"  # already posted: its resolve waits too
    assert len(host.posted) == 1 and host.replies == [] and host.resolved == []
    lift(proj)
    proj.commit()
    del host.find_pr
    assert reply() is False and post("u2", APPROVE) == "posted" and post("u2", APPROVE) == "posted"
    assert len(host.posted) == 2 and len(host.replies) == 2 and len(host.resolved) == 1


@pytest.mark.parametrize("seen_by", ["the check before", "the check of each call"])
def test_a_kill_between_a_post_and_its_resolve_only_delays_the_resolve(proj, tmp_path, seen_by):  # noqa: F811
    host = FakeForge()

    def post(uid, review):
        return review_post.post_round(proj, tmp_path, "p", "T-1", uid, review, "task/T-1", host)["outcome"]
    assert post("u1", CLEAN) == "posted"
    if seen_by == "the check before":
        real = host.post_review

        def post_review(*a, **k):
            stops.stop(proj, "p", stops.PROJECT)
            proj.commit()
            return real(*a, **k)
        host.post_review = post_review
    else:
        host.resolve_threads = stopped
    assert post("u2", APPROVE) == "held" and len(host.posted) == 2 and host.resolved == []
    stops.lift(proj, "p")
    proj.commit()
    host.__dict__.pop("resolve_threads", None)
    assert post("u2", APPROVE) == "posted" and len(host.posted) == 2 and len(host.resolved) == 1


def stopped(*a, **k):
    raise forge.Stopped()


def test_a_kill_between_two_replies_sends_the_rest_later_and_none_twice(proj, tmp_path):  # noqa: F811
    host = FakeForge()
    review_post.post_round(proj, tmp_path, "p", "T-1", "u1", CLEAN, "task/T-1", host)
    real = host.reply
    host.reply = lambda *a: stopped() if host.replies else real(*a)
    assert review_post.reply_fixed(proj, "p", "T-1", "abc", "task/T-1", host) == {"replied": 1, "held": True}
    host.reply = real
    assert review_post.reply_fixed(proj, "p", "T-1", "abc", "task/T-1", host) == {"replied": 1}
    assert len({cid for _, cid, _ in host.replies}) == len(host.replies) == 2


def test_a_stop_of_another_task_holds_nothing(proj, tmp_path):  # noqa: F811
    stops.stop_work(proj, "p", "T-2")
    assert review_post.post_round(proj, tmp_path, "p", "T-1", "u1", CLEAN, "task/T-1", FakeForge())["outcome"] == "posted"


# ---------------------------------------------------------------- in the app


def app(f, data, key, runner):
    """The app posts through its own host code; only the start of `gh` is fake."""
    (data / "known_hosts").mkdir(mode=0o700, exist_ok=True)
    configure(data, "demo", key, forge=FORGE)
    write_token(data)
    f.c.app.state.flow.pr_runner = runner

    async def reviewer(client, text, tools):
        await tools.review_report("approve", "Looks good.", [])
    f.script.on["reviewer"] = reviewer
    return f.c.app.state.flow


def reviewed(f):
    """The reviewer's run is over, and so are the steps it started: what was not posted by now is not posted."""
    f.until(lambda: f.sql("SELECT 1 FROM run r JOIN agent a ON a.project_id = r.project_id AND a.id = r.agent_id"
                          " WHERE a.role_id = 'reviewer' AND r.status != 'running'") and not f.c.app.state.flow.background,
            "the review and its steps are over")


@pytest.mark.parametrize("during", [1, 2, 3, 4])
@pytest.mark.parametrize(("hold", "lift"), HOLDS.values(), ids=HOLDS)
def test_a_stop_between_the_review_and_its_post_only_delays_it(build_flow, data_dir, hold, lift, during):  # noqa: F811
    """`during`: the stop comes during this call to the host. The 4th is the post itself."""
    f, gh, n = build_flow, StatefulGh(), SimpleNamespace(calls=0, at_stop=None)

    def runner(argv, **k):
        n.calls += 1
        out = gh(argv, **k)
        if n.at_stop is None and n.calls == during:
            with flow.conn() as c:
                hold(c, "demo", argv[argv.index("--head") + 1].removeprefix("task/") if "--head" in argv else n.tid)
                c.commit()
            n.at_stop = n.calls
        if "--head" in argv:
            n.tid = argv[argv.index("--head") + 1].removeprefix("task/")
        return out
    flow = app(f, data_dir, "/no/such/key", runner)
    tid = build_one(f)[0]
    reviewed(f)
    assert len(f.sql("SELECT 1 FROM held_step WHERE step = 'post_held'")) == 1
    assert n.calls == n.at_stop == during  # no call after the stop
    assert len(gh.reviews) == (1 if during == 4 else 0)
    reviewed_at = json.loads(f.sql("SELECT detail FROM audit_event WHERE action = 'started review'")[0]["detail"])["commit"]
    repo = f.sql("SELECT repo_path FROM project WHERE id = 'demo'")[0]["repo_path"]
    newer = run_git(repo, "commit-tree", f"{reviewed_at}^{{tree}}", "-p", reviewed_at, "-m", "newer")
    run_git(repo, "update-ref", f"refs/heads/task/{tid}", newer)  # the branch moves while the stop holds
    f.c.portal.call(flow._replay_held)
    f.until(lambda: not flow.background, "the steps are over")
    assert n.calls == during and len(f.sql("SELECT 1 FROM held_step WHERE step = 'post_held'")) == 1  # still stopped
    with flow.conn() as c:
        lift(c, "demo", tid)
        c.commit()
    for _ in range(2):  # a second replay posts nothing more
        f.c.portal.call(flow._replay_held)
        f.until(lambda: not flow.background, "the steps are over")
    [sent] = gh.reviews
    assert f.sql("SELECT 1 FROM held_step") == []
    if during < 4:  # a comment on the commit that was reviewed, not an approval of the newer one
        assert sent["commit_id"] == reviewed_at and newer[:12] not in sent["body"]
        assert sent["body"].startswith(f"Verdict for commit {reviewed_at[:12]} only: approved\nThis review was posted later. "
                                       "It does not cover any newer commit.")


def test_a_reply_that_a_kill_held_goes_out_once_when_the_lead_starts(build_flow, data_dir):  # noqa: F811
    f, host = build_flow, FakeForge()
    flow = app(f, data_dir, "/no/such/key", None)
    asked_for = []
    flow.forge_for = lambda project, task: asked_for.append(task) or host
    tid = build_one(f)[0]
    reviewed(f)
    assert host.posted
    with flow.conn() as c:
        review_post._save(c, "demo", tid, "u0", 5, 70, {0: 501}, [])  # an earlier round with one comment
        stops.stop(c, "demo", stops.PROJECT)
        c.commit()
    f.c.portal.call(flow.reply_held, "demo", tid)
    f.until(lambda: not flow.background, "the step is over")
    assert host.replies == [] and [r["step"] for r in f.sql("SELECT step FROM held_step")] == ["reply_held"]
    with flow.conn() as c:
        stops.lift(c, "demo")
        c.commit()
    for _ in range(2):
        f.c.portal.call(flow._replay_held)
        f.until(lambda: not flow.background, "the steps are over")
    assert set(asked_for) == {tid}  # the check before each call knows the task
    assert [cid for _, cid, _ in host.replies] == [501] and f.sql("SELECT 1 FROM held_step") == []


def test_an_approval_that_a_kill_came_after_resolves_the_earlier_threads_when_the_lead_starts(build_flow, data_dir):  # noqa: F811
    f = build_flow
    flow = app(f, data_dir, "/no/such/key", None)

    class Host(FakeForge):
        def post_review(self, *a, **kw):
            with flow.conn() as c:
                review_post._save(c, "demo", f.sql("SELECT id FROM task")[0]["id"], "u0", 5, 70, {0: 501}, [])  # an earlier round
                stops.stop(c, "demo", stops.PROJECT)
                c.commit()
            return super().post_review(*a, **kw)
    host = Host()
    flow.forge_for = lambda project, task: host
    build_one(f)
    reviewed(f)
    assert len(host.posted) == 1 and host.resolved == []
    with flow.conn() as c:
        stops.lift(c, "demo")
        c.commit()
    f.c.portal.call(flow._replay_held)
    f.until(lambda: not flow.background, "the steps are over")
    assert len(host.posted) == 1 and host.resolved == [(5, [501])]


def test_the_project_page_shows_a_review_that_was_not_posted(build_flow, data_dir):  # noqa: F811
    f, gh = build_flow, StatefulGh()
    app(f, data_dir, "/no/such/key", gh)

    async def reviewer(client, text, tools):
        await tools.review_report("approve", f"see {KEY}", [])
    f.script.on["reviewer"] = reviewer
    tid = build_one(f)[0]
    reviewed(f)
    [note] = f.get("/next").json()["not_pushed"]
    assert note["id"] == tid and "The review was not posted" in note["text"] and KEY not in note["text"]
    assert gh.reviews == [] and len(f.get(f"/tasks/{tid}/checks").json()["reviews"]) == 1
