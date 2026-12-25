"""A merge or a review that the end of the server cuts off goes on at the next start, and an older merge gate stays until
the new one is there. On the real app with scripted agents and real git."""

import asyncio
import contextlib
import sqlite3

import pytest

from moshpit import db, stops
from moshpit.flow import acceptance, checks, merge, reviewed
from moshpit.gates import approvals
from tests.flow_env import make_api
from tests.test_flow import build_flow  # noqa: F401  (a fixture)
from tests.test_approval_round import Round, holding, merge_gates


def snapshot(path, to):
    """The database as it is now. Put back later, it is what a crash at this moment leaves: nothing of the server's
    end is stored."""
    with contextlib.closing(sqlite3.connect(path)) as c, contextlib.closing(sqlite3.connect(to)) as copy:
        c.backup(copy)


@pytest.mark.parametrize("second_round", [False, True])
def test_a_review_that_a_crash_cuts_off_is_started_again(tmp_path, repo, monkeypatch, build_api, second_round):
    client, f = build_api()
    go, seen, hold = holding()
    with client:
        r = Round(f, "human", None if second_round else hold)
        if second_round:
            gate, r.on_review = r.gate(), hold
            f.ok(f.decide(gate["id"], "reject", note="name it better"))
        f.until(lambda: seen, "the review")
        path = client.app.state.db_path
        snapshot(path, tmp_path / "crash.db")
    go.append(1)
    snapshot(tmp_path / "crash.db", path)
    r.on_review = None
    with r.next_server(make_api(tmp_path, repo, monkeypatch, existing_project=True, auto_merge_request=True)):
        r.open_gate()
        assert len(r.reviews()) == 1 + second_round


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


def test_a_start_asks_for_the_gate_that_a_yes_to_an_older_one_was_about_to_ask_for(build_flow):  # noqa: F811
    r = Round(build_flow)
    flow, gate = r.f.c.app.state.flow, r.gate()
    r.commit("late")
    later, flow._later = flow._later, lambda *a: None  # the server ends right after the answer
    assert r.decide(gate, "human") == "BRANCH_MOVED"
    flow._later = later
    r.auto(True)
    r.f.c.portal.call(flow._after_boot)
    r.open_gate()
    assert len(r.reviews()) == 1


def test_a_failed_merge_check_closes_the_gate_of_the_earlier_commit(build_flow, monkeypatch):  # noqa: F811
    r = Round(build_flow)
    r.gate()
    r.commit("late")
    monkeypatch.setattr(checks, "merged_with_main", lambda *a, **kw: {"ok": False, "reason": "error"})
    r.f.post(f"/tasks/{r.tid}/merge-request")
    r.f.wait_task(r.tid, "stuck")
    assert [s for s, _ in merge_gates(r.f)] == ["withdrawn"]


def test_a_gate_that_could_not_be_stored_leaves_nothing_half_done(build_flow, monkeypatch):  # noqa: F811
    r = Round(build_flow)
    r.gate()
    r.commit("late")
    real = approvals.raise_gate

    def fails_late(c, bus, pid, gate, title, **kw):
        real(c, bus, pid, gate, title, **{k: v for k, v in kw.items() if k != "effects"}, defer=[])
        raise RuntimeError("the disk is full")

    monkeypatch.setattr(approvals, "raise_gate", lambda c, bus, pid, gate, *a, **kw: (
        fails_late if gate == "merge" else real)(c, bus, pid, gate, *a, **kw))
    r.f.post(f"/tasks/{r.tid}/merge-request")
    r.f.wait_task(r.tid, "stuck")
    assert [s for s, _ in merge_gates(r.f)] == ["withdrawn"]


def test_a_task_that_waits_for_its_own_builder_does_not_ask_for_an_agent(build_flow):  # noqa: F811
    r = Round(build_flow)
    go, seen, hold = holding()

    async def review(client, text, tools):
        if not seen:
            await tools.review_report("changes", "no", [{"severity": "blocking", "file": "add.py", "text": "bad"}])
            return await hold()  # the reviewer's run has not ended, so the builder is not started yet
        await tools.review_report("approve", "ok", [])

    r.f.script.on["reviewer"] = review
    r.f.ok(r.f.post(f"/tasks/{r.tid}/review/start"), 201)
    [row] = r.f.until(lambda: r.f.sql("SELECT kind, role FROM start_queue"), "the builder waits")
    assert (row["kind"], row["role"]) == ("builder_restart", "backend-dev")
    assert r.f.get("/next").json()["action"]["kind"] != "no_agent"
    go.append(1)
