"""A merge that was approved but did not run is asked for again at the next start of the server, and a task that waits
for something else is left alone."""

import asyncio

import pytest

from moshpit import db, stops
from moshpit.flow import acceptance, merge
from tests.flow_env import make_api
from tests.test_flow import build_flow  # noqa: F401  (a fixture)
from tests.test_approval_round import Round
from tests.test_merge_after_restart import snapshot


@pytest.mark.parametrize("late", [False, True], ids=["same commit", "a commit while no server ran"])
def test_a_crash_between_the_yes_and_the_merge_asks_again(tmp_path, repo, monkeypatch, build_api, late):
    """Nothing is merged on the old yes, and a newer commit is checked first."""
    client, f = build_api()
    with client:
        r = Round(f)
        path, gate = client.app.state.db_path, r.gate()

        def ends(*a, **kw):
            snapshot(path, tmp_path / "crash.db")
            raise merge.GateError(409, "MERGE_BLOCKED", "this server does not get to it")

        with monkeypatch.context() as m:
            m.setattr(merge, "merge_task", ends)
            assert r.decide(gate, "human") == "MERGE_BLOCKED"
        r.idle()
    snapshot(tmp_path / "crash.db", path)
    if late:
        r.commit("late")
    with r.next_server(make_api(tmp_path, repo, monkeypatch, existing_project=True, auto_merge_request=True)):
        new = r.open_gate()
        assert new["id"] != gate["id"] and r.on_main() is None and len(r.reviews()) == 1
        assert r.decide(new, "human") is None
        r.f.wait_task(r.tid, "done")
        assert r.on_main() == ("# late" if late else "# built 1")


@pytest.mark.parametrize("why", ["project stopped", "task stopped", "scenarios are pending", "a person asks", "changes asked for"])
def test_a_start_leaves_a_task_alone_that_waits_for_something_else(build_flow, monkeypatch, why):  # noqa: F811
    r = Round(build_flow)
    flow, asked = r.f.c.app.state.flow, []

    async def ask(pid, tid):
        asked.append(tid)

    flow._auto_merge_request = ask
    r.f.c.portal.call(flow._after_boot)
    r.f.until(lambda: asked == [r.tid], "it is asked for when nothing is in the way")
    with db.connect(r.f.c.app.state.db_path) as c:
        if why == "project stopped":
            stops.stop(c, "demo", stops.PROJECT)
        elif why == "task stopped":
            stops.stop_work(c, "demo", r.tid)
        elif why == "changes asked for":
            c.execute("UPDATE review SET verdict = 'changes'")
        c.commit()
    if why == "scenarios are pending":
        monkeypatch.setattr(acceptance, "merge_wait", lambda *a: "not approved yet")
    r.auto(why != "a person asks")
    r.f.c.portal.call(flow._ask_left_merges)
    r.f.c.portal.call(asyncio.sleep, 0.1)
    assert asked == [r.tid]
