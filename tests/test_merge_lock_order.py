"""A merge and a roadmap write that arrive together both finish: every path takes the DB lock before the repo lock."""

import threading
import time

from moshpit import db
from moshpit.flow import merge
from moshpit.integrations import push
from tests.flow_env import GOOD_ADD, builder
from tests.test_branch_delete import merged_flow
from tests.test_flow import build_flow, manual  # noqa: F401  (fixtures)


def test_merge_and_roadmap_write_during_a_slow_git_merge_both_finish(manual, monkeypatch):
    f = manual
    f.script.on["backend-dev"] = builder({"add.py": GOOD_ADD})
    ids = f.plan_and_approve_specs()
    f.until(lambda: f.task(ids[0])["status"] == "ready", "ready")
    f.ok(f.post(f"/tasks/{ids[0]}/assign"), 201)
    f.wait_task(ids[0], "review")
    f.ok(f.post(f"/tasks/{ids[0]}/checks/run"))
    tid = ids[0]
    approval = f.ok(f.post(f"/tasks/{tid}/merge-request"), 201)["approval"]["id"]

    real_git, in_merge = merge.git_bytes, threading.Event()

    def slow_git(repo, *args, **kw):
        if "merge" in args and "--no-ff" in args:
            in_merge.set()
            time.sleep(1.5)  # noqa: TID251  holds a `git merge` open so the second writer arrives inside it; no assert on how long
        return real_git(repo, *args, **kw)

    monkeypatch.setattr(merge, "git_bytes", slow_git)
    out: dict = {}

    def do_merge():
        out["merge"] = f.decide(approval)

    t = threading.Thread(target=do_merge)
    t.start()
    assert in_merge.wait(10)
    hold = f.c.put(f"{f.p}/roadmap/item/R-1/after", json={"after": []})
    t.join(60)
    assert not t.is_alive(), "the merge is still running"  # a lock-order deadlock shows here
    assert hold.status_code == 200, hold.text
    assert out["merge"].status_code < 300, out["merge"].text
    assert out["merge"].json()["effects"]["merge"]["outcome"] == "merged"
    assert f.task(tid)["status"] == "done"


def test_a_db_writer_does_not_wait_for_the_push_after_a_branch_delete(build_flow, tmp_path, monkeypatch, data_dir):
    f = build_flow
    real_git, in_push, writer_done = push._git, threading.Event(), threading.Event()
    seen: dict = {}

    def slow_push(repo, *args, env=None, **kw):
        if "push" in args and any(a.endswith(":refs/heads/main") for a in args):  # the merge commit is pinned
            in_push.set()
            # a push over a slow network: it goes on until the DB writer is done. A writer that waits for the push
            # cannot finish first, so this wait ends by its limit and `writer_done` is still unset.
            seen["writer_done_inside_push"] = writer_done.wait(20)
        return real_git(repo, *args, env=env, **kw)

    monkeypatch.setattr(push, "_git", slow_push)

    def writer():
        assert in_push.wait(30)
        con = db.connect(f.c.app.state.db_path)
        db.begin_write(con)
        con.commit()
        con.close()
        writer_done.set()

    t = threading.Thread(target=writer)
    t.start()
    _tid, _branch, _bare, m = merged_flow(f, data_dir, push_on=True)
    t.join(30)
    assert in_push.is_set()
    assert m["branches"]["local"] == "deleted"
    assert seen["writer_done_inside_push"], "a DB writer waited for the push to end"
