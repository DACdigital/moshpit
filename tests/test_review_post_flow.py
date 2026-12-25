"""The review flow posts each round on the pull request and answers it in the fix round (fake host, no gh)."""

import pytest

from moshpit.integrations import review_post
from tests.waiting import until
from tests.test_flow import GOOD_ADD, build_flow  # noqa: F401  (fixtures and constants)
from tests.test_flow import flow  # noqa: F401


class FakeForge:
    def __init__(self):
        self.posted, self.replies, self.resolved = [], [], []

    def find_pr(self, branch):
        return 7

    def find_posted(self, pr, review, uid, known):
        return None

    def post_review(self, pr, review, uid=None, done=None, on_comment=None):
        self.posted.append(review)
        n = len(self.posted)
        return {"review_id": n, "comments": {0: 100 + n} if review["findings"] else {}}

    def reply(self, pr, comment_id, body):
        self.replies.append((comment_id, body))

    def resolve_threads(self, pr, ids):
        self.resolved.append(list(ids))
        return len(ids)


@pytest.mark.parametrize("delay_first_post", [False, True], ids=["prompt", "first-post-late"])
def test_rounds_are_posted_replied_and_resolved(build_flow, monkeypatch, delay_first_post):
    """`first-post-late`: the fix round can end before round one is on the pull request (a loaded machine). The
    reply and the resolve must still happen, in the order the rounds were posted."""
    f = build_flow
    host = FakeForge()
    f.c.app.state.flow.forge_for = lambda project, task: host
    real, delayed = review_post.post_round, []

    def post_round(*a, **kw):
        if delay_first_post and not delayed:
            delayed.append(1)
            # hold the first post until the fix round has been reviewed: it ends before round one is on the PR
            until(lambda: len(rounds) >= 2, "the fix round was reviewed before round one was posted", wait_s=30)
        return real(*a, **kw)

    monkeypatch.setattr(review_post, "post_round", post_round)
    rounds = []

    async def reviewer(client, text, tools):
        rounds.append(text)
        if len(rounds) == 1:
            await tools.review_report("changes", "needs a docstring",
                                      [{"severity": "blocking", "file": "add.py", "line": 1, "text": "missing docstring"}])
        else:
            await tools.review_report("approve", "good", [])

    f.script.on["reviewer"] = reviewer
    tries = []

    async def backend(client, text, tools):
        from tests.flow_env import commit_in
        tries.append(text)
        body = GOOD_ADD if len(tries) == 1 else GOOD_ADD + "\n\ndef other():\n    return 1\n"
        commit_in(client.options.cwd, {"add.py": body}, f"try {len(tries)}")
        await tools.done("ready", [])

    f.script.on["backend-dev"] = backend
    ids = f.plan_and_approve_specs()
    f.until(lambda: f.task(ids[0])["status"] == "ready", "ready")
    f.ok(f.post("/build/dispatch"))
    f.until(lambda: len(host.posted) == 2 and host.resolved, "both rounds posted and resolved")
    assert [r["verdict"] for r in host.posted] == ["changes", "approve"]
    assert host.posted[0]["findings"][0]["file"] == "add.py"
    assert len(host.replies) == 1 and host.replies[0][0] == 101 and host.replies[0][1].startswith("Fixed in ")
    assert host.resolved == [[101]]


def test_no_supported_host_posts_nothing_and_does_not_break_the_review(build_flow):
    f = build_flow  # the test repo has no origin: the default host lookup gives None
    seen = []

    async def reviewer(client, text, tools):
        seen.append(1)
        await tools.review_report("approve", "fine", [])

    f.script.on["reviewer"] = reviewer
    from tests.test_flow import build_one
    ids = build_one(f)
    f.until(lambda: seen and f.get(f"/tasks/{ids[0]}/checks").json()["reviews"], "review stored")


def test_post_lock_runs_one_user_at_a_time_and_is_dropped_when_the_last_leaves(build_flow):
    """Rounds and fix replies of one task go out in order; a finished task leaves no lock behind."""
    import asyncio

    svc = build_flow.c.app.state.flow
    events = []
    inside = []  # how many users of t1 are inside at each entry
    present_while_others_wait = []
    late = []

    async def user(n, key):
        async with svc._post_lock(*key):
            events.append(("in", key, n))
            if key == ("p", "t1"):
                inside.append(sum(1 for e in events if e[1] == key and e[0] == "in")
                              - sum(1 for e in events if e[1] == key and e[0] == "out"))
            if n == 1 and key == ("p", "t1"):
                # user 0 has left, user 2 still waits: the lock entry must still be there, and a user
                # who arrives now (3) must queue on the same lock, not get a fresh one
                present_while_others_wait.append(key in svc._post_locks)
                late.append(asyncio.create_task(user(3, key)))
            await asyncio.sleep(0.01)  # a second user of the same task must wait here
            events.append(("out", key, n))

    async def go():
        await asyncio.gather(*(user(n, ("p", "t1")) for n in range(3)), user(9, ("p", "t2")))
        await asyncio.gather(*late)

    build_flow.c.portal.call(go)
    t1 = [e for e in events if e[1] == ("p", "t1")]
    assert [e[0] for e in t1] == ["in", "out"] * 4  # never two users inside at once, the late one included
    assert inside == [1, 1, 1, 1]
    assert present_while_others_wait == [True]
    assert svc._post_locks == {}  # nothing kept for the finished tasks
