"""A merge and a roadmap write that arrive together both finish: every path takes the DB lock before the repo lock."""

import threading
import time

from moshpit.flow import merge
from tests.flow_env import GOOD_ADD, builder
from tests.test_flow import manual  # noqa: F401  (fixture)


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

    real_git, in_merge = merge.git, threading.Event()

    def slow_git(repo, *args, **kw):
        if "merge" in args and "--no-ff" in args:
            in_merge.set()
            time.sleep(1.5)  # a slow `git merge` while another writer arrives
        return real_git(repo, *args, **kw)

    monkeypatch.setattr(merge, "git", slow_git)
    out: dict = {}

    def do_merge():
        out["merge"] = f.decide(approval)

    t = threading.Thread(target=do_merge)
    start = time.monotonic()
    t.start()
    assert in_merge.wait(10)
    hold = f.c.put(f"{f.p}/roadmap/item/R-1/after", json={"after": []})
    t.join(60)
    elapsed = time.monotonic() - start
    assert hold.status_code == 200, hold.text
    assert out["merge"].status_code < 300, out["merge"].text
    assert out["merge"].json()["effects"]["merge"]["outcome"] == "merged"
    assert f.task(tid)["status"] == "done"
    assert elapsed < 15, f"both calls should finish in seconds, took {elapsed:.1f}s"
