"""A merge or a review that the end of the server cuts off goes on at the next start, and an older merge gate stays until
the new one is there. On the real app with scripted agents and real git."""

import asyncio
import contextlib
import sqlite3

import pytest

from moshpit import audit, db, stops
from moshpit.flow import acceptance, checks, merge, retry, reviewed
from moshpit.gates import approvals, tasks
from tests.flow_env import make_api
from tests.raised_gates import open_gate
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


def cut_off(r, tmp_path, monkeypatch, repo, step):
    """`step` runs while nothing sends a task back; then another server starts on what is stored at that moment."""
    flow, cut, path = r.f.c.app.state.flow, [], r.f.c.app.state.db_path

    async def ends(*a, **kw):
        if not cut:
            snapshot(path, tmp_path / "crash.db")
            cut.append(1)
        return "unchanged"

    monkeypatch.setattr(flow, "_send_back", ends)
    step()
    r.f.until(lambda: cut, "the server ends before the task goes back")
    return lambda: snapshot(tmp_path / "crash.db", path)


@pytest.mark.parametrize("why", ["rejected", "review"])
def test_a_task_that_was_about_to_go_back_goes_back_at_the_next_start(tmp_path, repo, monkeypatch, build_api, why):
    client, f = build_api()
    with client:
        r = Round(f)
        gate = r.gate() if why == "rejected" else None

        async def changes(client, text, tools):
            await tools.review_report("changes", "no", [{"severity": "blocking", "file": "add.py", "text": "name it better"}])

        def step():
            if gate:
                f.ok(f.decide(gate["id"], "reject", note="name it better"))
            else:
                f.script.on["reviewer"] = changes
                f.ok(f.post(f"/tasks/{r.tid}/review/start"), 201)

        put_back = cut_off(r, tmp_path, monkeypatch, repo, step)
    put_back()
    told = []

    async def build(client, text, tools):
        told.append(text)
        await r.build(client, text, tools)

    with r.next_server(make_api(tmp_path, repo, monkeypatch, existing_project=True, auto_merge_request=True)):
        r.f.script.on["backend-dev"] = build
        r.f.until(lambda: r.built == 2, "the builder has it again")
        assert "name it better" in told[0]
        r.open_gate()
        assert len(r.reviews()) == (2 if why == "rejected" else 3) and r.on_main() is None  # round 2 has its own review


def test_the_last_review_of_the_limit_does_not_send_the_task_back_at_the_next_start(tmp_path, repo, monkeypatch, build_api):
    client, f = build_api()
    with client:
        r = Round(f)

        async def changes(client, text, tools):
            await tools.review_report("changes", "no", [{"severity": "blocking", "file": "add.py", "text": "name it better"}])

        def step():
            f.script.on["reviewer"] = changes
            f.ok(f.post(f"/tasks/{r.tid}/review/start"), 201)

        put_back = cut_off(r, tmp_path, monkeypatch, repo, step)
        path = f.c.app.state.db_path
    put_back()
    with db.connect(path) as c:
        for n in range(retry.ROUNDS_CAP - 1):  # with the one above: as many in a row as the limit
            audit.record(c, "demo", "reported review", "task", r.tid, {"verdict": "changes", "run": f"other-{n}"}, actor_type="agent")
        c.commit()
    with r.next_server(make_api(tmp_path, repo, monkeypatch, existing_project=True, auto_merge_request=True)):
        r.f.until(lambda: r.f.task(r.tid)["status"] != "review", "the start decides")
        assert r.f.task(r.tid)["status"] == "stuck" and r.built == 1
        failed, = r.actions("review step failed")
        assert failed["detail"]["code"] == "REVIEW_ROUNDS"


def test_a_failed_merge_check_that_was_about_to_send_the_task_back_is_made_again(tmp_path, repo, monkeypatch, build_api):
    """It had closed the gate of the earlier commit: that is moshpit's own no, not an answer."""
    client, f = build_api()
    with client:
        r = Round(f)
        r.gate()
        r.commit("late")
        with monkeypatch.context() as m:
            m.setattr(checks, "merged_with_main", lambda *a, **kw: {"ok": False, "reason": "tests"})
            put_back = cut_off(r, tmp_path, m, repo, r.waive)
    put_back()
    with r.next_server(make_api(tmp_path, repo, monkeypatch, existing_project=True, auto_merge_request=True)):
        assert r.open_gate()["payload"]["head"] == r.head()


@pytest.mark.parametrize("why", ["open gate", "stopped", "moved on"])
def test_a_start_sends_no_task_back_that_waits_or_has_moved(build_flow, why):  # noqa: F811
    r = Round(build_flow)
    flow, gate = r.f.c.app.state.flow, r.gate()
    sent, real = [], flow._send_back

    async def note(*a, **kw):
        sent.append(a)

    flow._send_back = note
    r.f.ok(r.f.decide(gate["id"], "reject", note="name it better"))
    r.f.until(lambda: len(sent) == 1, "the normal send-back")
    page = r.f.get("/next").json()  # moshpit makes this move by itself: nobody is asked to look at it meanwhile
    assert page["stalled"] == [] and page["action"]["kind"] != "stuck"
    with db.connect(r.f.c.app.state.db_path) as c:
        if why == "stopped":
            stops.stop(c, "demo", stops.PROJECT)
        elif why == "moved on":
            tasks.apply_transition(c, "demo", r.tid, "building", actor_type="moshpit", actor_id="moshpit", via="checks")
            tasks.apply_transition(c, "demo", r.tid, "review", actor_type="agent", actor_id="A-01", via="done")
        c.commit()
    if why == "open gate":
        open_gate(r.f.c.app, gate="merge", title="merge", task_id=r.tid, role="backend-dev", payload={"head": r.head()})
    r.on_review = None
    r.f.c.portal.call(flow.stalled_pass)
    assert len(sent) == 1
    if why == "stopped":
        with db.connect(r.f.c.app.state.db_path) as c:
            c.execute("DELETE FROM start_stop")
            c.commit()
        r.f.c.portal.call(flow.stalled_pass)
        assert len(sent) == 2
    flow._send_back = real
