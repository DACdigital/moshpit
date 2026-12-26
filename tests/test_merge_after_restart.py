"""A merge that the end of the server cuts off before its gate is there goes on at the next start, and an older merge
gate stays until the new one is there. On the real app with scripted agents and real git. What else goes on at a start:
test_yes_after_restart.py and test_task_after_restart.py."""

import asyncio
import contextlib
import sqlite3

import pytest

from moshpit.flow import checks, reviewed
from moshpit.gates import approvals
from tests.flow_env import make_api
from tests.test_flow import build_flow  # noqa: F401  (a fixture)
from tests.test_approval_round import Round, merge_gates


def snapshot(path, to):
    """The database as it is now. Put back later, it is what a crash at this moment leaves: nothing of the server's
    end is stored."""
    with contextlib.closing(sqlite3.connect(path)) as c, contextlib.closing(sqlite3.connect(to)) as copy:
        c.backup(copy)


@pytest.mark.parametrize("at", ["approved", "merge check", "new gate"])
@pytest.mark.parametrize("older_gate", [False, True], ids=["no gate before", "an older gate"])
def test_a_crash_between_the_approval_and_the_gate_leaves_no_task_without_one(tmp_path, repo, monkeypatch, build_api, older_gate, at):
    client, f = build_api()
    crash = tmp_path / "crash.db"
    with client:
        r = Round(f)
        path = client.app.state.db_path

        def crash_in(module, name):
            real = getattr(module, name)

            def noted(*a, **kw):
                out = real(*a, **kw) if name == "approved" else None
                if (out or name != "approved") and not crash.exists():
                    snapshot(path, crash)
                return real(*a, **kw) if out is None else out
            monkeypatch.setattr(module, name, noted)

        if older_gate:
            r.gate()
            r.commit("late")
        crash_in(*{"approved": (reviewed, "approved"), "merge check": (checks, "merged_with_main"),
                   "new gate": (approvals, "raise_gate")}[at])
        if older_gate:
            assert f.post(f"/tasks/{r.tid}/merge-request").status_code == 409
        else:
            r.waive()
        r.open_gate()
        r.idle()
        assert len(merge_gates(f)) == 1 + older_gate
    snapshot(crash, path)
    with contextlib.closing(sqlite3.connect(path)) as c:  # nothing is closed before the new gate is there
        assert [s for s, in c.execute("SELECT status FROM approval WHERE gate = 'merge'")] == ["open"] * older_gate
    with r.next_server(make_api(tmp_path, repo, monkeypatch, existing_project=True, auto_merge_request=True)):
        r.open_gate()
        r.idle()
        assert sorted(s for s, _ in merge_gates(r.f)) == ["open"] + ["withdrawn"] * older_gate
        assert len(r.reviews()) == 1


def test_a_start_asks_for_no_merge_again_that_somebody_has_answered(build_flow, monkeypatch):  # noqa: F811
    """A gate that a person took back, and a merge that was refused and waits for a retry on its card."""
    r = Round(build_flow)
    flow = r.f.c.app.state.flow
    r.auto(True)

    def start_again():
        r.f.c.portal.call(flow._after_boot)
        r.idle()
        r.f.c.portal.call(asyncio.sleep, 0.3)

    first = r.gate()
    start_again()
    assert [s for s, _ in merge_gates(r.f)] == ["open"]
    r.f.ok(r.f.decide(first["id"], "withdraw"))
    start_again()
    assert [s for s, _ in merge_gates(r.f)] == ["withdrawn"]
    second = r.gate()
    (r.f.repo / "add.py").write_text("in the way")
    assert r.decide(second, "human") == "MERGE_BLOCKED"
    start_again()
    assert sorted(s for s, _ in merge_gates(r.f)) == ["approved", "withdrawn"]
    monkeypatch.setattr(checks, "merged_with_main", lambda *a, **kw: {"ok": False, "reason": "error"})
    assert r.f.post(f"/tasks/{r.tid}/merge-request").status_code == 409  # a new request fails: the card keeps its retry
    assert sorted(s for s, _ in merge_gates(r.f)) == ["approved", "withdrawn"]
