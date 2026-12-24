"""A slow mirror call of one project (a setup, an import, a fetch: up to minutes) must not hold up another project: its
merge and its plan writes take the repo lock, which all projects share."""

import threading

import pytest

from moshpit import mirror
from moshpit.flow.gitio import commit_paths
from tests.test_flow import build_flow  # noqa: F401  (fixture)
from tests.test_merge_failed import _merge_request


@pytest.fixture
def slow_mirror(data_dir):
    """Project `other` has one mirror call under way and a second one that waits for it, both in this process."""
    mirror.create(data_dir, "other", "main", repo_path=None)
    holds, second, end = threading.Event(), threading.Event(), threading.Event()

    def fetch():
        with mirror.opened(data_dir, "other", "main"):
            holds.set()
            end.wait(120)

    def next_call():
        second.set()
        with mirror.opened(data_dir, "other", "main"):
            pass
    threads = [threading.Thread(target=fetch, daemon=True), threading.Thread(target=next_call, daemon=True)]

    def start():
        threads[0].start()
        assert holds.wait(30)
        threads[1].start()
        assert second.wait(30)
        threads[1].join(0.3)
        assert all(t.is_alive() for t in threads)
    yield start, threads
    end.set()
    for t in threads:
        if t.ident:
            t.join(30)


def test_a_merge_and_a_plan_write_run_while_another_project_fetches(build_flow, data_dir, slow_mirror):  # noqa: F811
    f = build_flow
    start, threads = slow_mirror
    tid, res = _merge_request(f, data_dir)
    start()
    out: dict = {}

    def work():
        (f.repo / "plan.md").write_text("plan\n")
        out["plan"] = commit_paths(f.repo, ["plan.md"], "Write the plan")
        out["merge"] = f.ok(f.decide(res["approval"]["id"]))["effects"]["merge"]["outcome"]
    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(60)
    assert out.get("plan") and out.get("merge") == "merged" and f.task(tid)["status"] == "done"
    assert all(x.is_alive() for x in threads)  # the other project was still busy the whole time
