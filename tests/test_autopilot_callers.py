"""Who makes the autonomous flow go on: a run end, a start that failed, the server start and the dispatcher's tick."""

import asyncio
from functools import partial
import threading
from functools import partial

import pytest

from moshpit.gates import approvals
from moshpit.workers.base import AuthStatus
from tests.autopilot_world import SWITCH
from tests.flow_env import make_api
from tests.test_autopilot_advance import (advance, autonomous, busy_designer, designers, draws, flow, gates,  # noqa: F401
                                          goes_on, rows, stop_designer, told)
from tests.test_autopilot_failed_runs import crashes, gave_up
from tests.test_autopilot_no_run import sql_now
from tests.test_autopilot_turns import tries
from tests.waiting import hold_open


async def refused(seat):
    return AuthStatus(False, None, "not logged in")


def refuse_starts(f):
    f.c.app.state.runs.auth_check, f.c.app.state.runs.adapter.check = True, refused


def card(f):
    out = f.ok(f.get("/next"))
    return out["action"]["title"], out["action"]["detail"], out["waiting_on"]


def settled(f):
    f.until(lambda: not f.c.app.state.flow.background, "nothing in the background")


def go_on(f, n=1):
    for _ in range(n):
        f.c.portal.call(f.c.app.state.flow.go_on)
        settled(f)


@pytest.fixture
def server(tmp_path, repo, monkeypatch):
    """`server(first)` starts a server on the same database; the first one also makes the project."""
    monkeypatch.setattr(SWITCH, True)

    def start(first=False, tick_s=0, **kw):
        client, f = make_api(tmp_path, repo, monkeypatch, existing_project=not first, dispatch_auto=bool(tick_s), **kw)
        client.app.state.flow.dispatcher.tick_s = tick_s
        assert first or client.app.state.flow.go_on  # code without the callers fails here, not after each long wait
        return client, f

    client, f = start(first=True)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.sign_discovery()
        autonomous(f)
    return start


def test_after_a_run_end_the_next_step_follows(goes_on):
    f = goes_on
    f.script.on["designer"] = draws
    go_on(f)
    f.until(lambda: gates(f), "the design gate")
    settled(f)
    assert len(gates(f)) == 1 and designers(f) == 1


def test_a_crash_is_tried_again_until_moshpit_gives_up(goes_on):
    f = goes_on
    f.script.on["designer"] = crashes
    go_on(f)
    f.until(lambda: gave_up(f), "gave up")
    settled(f)
    assert gave_up(f) == [("design", 3)] and designers(f) == len(tries(f)) == 3


@pytest.mark.parametrize("queued", [False, True], ids=["at once", "from the queue"])
def test_a_start_that_failed_is_tried_again(goes_on, queued):
    f = goes_on
    mgr = f.c.app.state.runs
    refuse_starts(f)
    if queued:
        mgr.global_cap = 0  # no free slot
    go_on(f)
    if queued:
        assert tries(f) == []
        mgr.global_cap = None
        f.c.portal.call(mgr.wake_queue)
    f.until(lambda: gave_up(f), "gave up")
    settled(f)
    assert gave_up(f) == [("design", 3)] and designers(f) == len(tries(f)) == 3


def test_a_server_start_takes_the_next_step(server):
    client, f = server()
    release = busy_designer(f)
    with client:
        f.until(lambda: designers(f) == 1, "the designer")
        release.set()


def test_the_tick_takes_the_next_step_once(server):
    client, f = server(tick_s=0.02)
    release = busy_designer(f)
    with client:
        f.until(lambda: designers(f) == 1, "the designer of the server start")
        stop_designer(f)
        f.until(lambda: not f.c.app.state.runs.live, "stopped by a person")
        settled(f)
        assert designers(f) == 1
        sql_now(f, "DELETE FROM stop_work")  # no event tells of it: only the tick can see it
        f.until(lambda: designers(f) == 2, "the designer of the tick")
        ticks(f)
        assert designers(f) == 2
        release.set()


def ticks(f, n=5):
    """Wait until the dispatcher has ticked `n` more times: each tick makes a pass for a ready task."""
    flow, seen = f.c.app.state.flow, []
    was = flow.go_on

    async def counted():
        seen.append(1)
        await was()
    flow.go_on = counted
    f.until(lambda: len(seen) >= n, "more ticks")
    flow.go_on = was


def test_a_tick_that_fails_is_not_the_last(server, caplog):
    client, f = server(tick_s=0.02)
    release = busy_designer(f)
    with client:
        sql_now(f, "ALTER TABLE task RENAME TO task_away")
        f.until(lambda: "the tick failed" in caplog.text, "a failed tick")
        sql_now(f, "ALTER TABLE task_away RENAME TO task")
        ticks(f)
        release.set()


def test_an_autonomous_flow_that_cannot_be_read_does_not_stop_the_dispatcher(server):
    client, f = server(tick_s=0.02)
    release = busy_designer(f)
    flow = client.app.state.flow
    asked = []
    with client:
        async def broken():
            raise RuntimeError("the database is busy")
        flow.go_on = broken
        was = flow.dispatcher.poke
        flow.dispatcher.poke = lambda pid: asked.append(pid) or was(pid)
        sql_now(f, "INSERT INTO task (project_id, id, uid, phase_id, title, status, branch, created_by, created_at) SELECT"
                   " 'demo', 'T-9', 't9', 'build', 'x', 'ready', 'b', 'm', 't'")
        f.until(lambda: len(asked) > 1, "the dispatcher looks at ready tasks at each tick")
        release.set()


def test_the_error_of_one_project_stops_neither_the_others_nor_the_server_start(server, tmp_path, caplog):
    client, f = server()
    release = busy_designer(f)
    with client.app.state.flow.conn() as c:  # "aaa" comes first and every step of it fails
        cols = ", ".join(r["name"] for r in c.execute("PRAGMA table_info(project)") if r["name"] not in ("id", "uid"))
        c.execute(f"INSERT INTO project (id, uid, {cols}) SELECT 'aaa', 'aaa', {cols} FROM project WHERE id = 'demo'")
        c.execute("UPDATE project SET autonomy = 'autonomous', current_phase = 'design' WHERE id = 'aaa'")
        c.execute("CREATE TRIGGER no_aaa BEFORE INSERT ON audit_event WHEN NEW.project_id = 'aaa'"
                  " BEGIN SELECT RAISE(ABORT, 'boom'); END")
        c.commit()
    with client:
        f.until(lambda: designers(f) == 1, "the designer of the other project")
        f.until(lambda: "the next step of aaa failed" in caplog.text, "the error is in the log")
        release.set()


def test_with_the_switch_off_nothing_goes_on(server, monkeypatch):
    monkeypatch.setattr(SWITCH, False)
    client, f = server(tick_s=0.02)
    with client:
        ticks(f)
        settled(f)
        refuse_starts(f)
        assert f.post("/design/start").status_code < 500
        settled(f)
        assert designers(f) == 1 and tries(f) == []


@pytest.mark.parametrize("off", ["switch off", "supervised"])
def test_no_background_step_is_made_where_moshpit_has_no_step(goes_on, monkeypatch, off):
    f = goes_on
    flow = f.c.app.state.flow
    settled(f)

    async def made():
        before = set(flow.background)
        await flow.go_on()
        return len(set(flow.background) - before)
    if off == "switch off":
        monkeypatch.setattr(SWITCH, False)
    else:
        f.ok(f.c.put(f"{f.p}/autonomy", json={"autonomy": "supervised"}))
        settled(f)
    assert f.c.portal.call(made) == 0


def test_no_second_run_starts_while_the_end_of_the_first_is_not_stored(goes_on):
    f = goes_on
    mgr = f.c.app.state.runs
    mgr.db_retry_s = 0.05
    sql_now(f, "CREATE TRIGGER busy BEFORE UPDATE ON run WHEN NEW.status = 'failed' BEGIN INSERT INTO nowhere VALUES (1); END")
    f.script.on["designer"] = crashes
    go_on(f)
    f.until(lambda: not f.c.app.state.flow.live_run("demo", "designer"), "the designer has crashed")
    f.c.portal.call(f.c.app.state.flow.go_on)
    go_on(f)
    assert designers(f) == 1
    assert f.c.app.state.runs.role_busy("demo", "designer")  # what every step asks before it starts a run
    r = f.post("/design/start")
    assert r.status_code == 409 and "just ending; try again" in r.json()["error"]["message"]
    sql_now(f, "DROP TRIGGER busy")
    f.until(lambda: gave_up(f), "gave up")
    settled(f)
    assert designers(f) == len(tries(f)) == 3


OPEN_TRY = "the designer's turn ended with its question still open. It said: I go on when you answer"


def refuse_rows(f, action):
    """Every audit row with this action fails, as on a broken database."""
    sql_now(f, f"CREATE TRIGGER no_row BEFORE INSERT ON audit_event WHEN NEW.action = '{action}'"
               " BEGIN SELECT RAISE(ABORT, 'boom'); END")


async def draws_nothing(client, text, tools):
    pass


def asks_and_is_done(how, drawn):
    async def turn(client, text, tools):
        if drawn:
            await draws(client, text, tools)
        if how == "ask":
            await tools.ask("Which grid?", ["a", "b"], "a", "legal", why="The grid decides what gets built.",
                            option_effects=["a: build the a grid.", "b: build the b grid."])
        else:
            await tools.ask_po("Which colour?", "c", ["red", "blue"], "red", True, "legal",
                               why="The colour decides the label.",
                               option_effects=["red: ship the red label.", "blue: ship the blue label."])
        await tools.done("I go on when you answer", [])
    return turn


def answer(f):
    """A person answers the designer's open question."""
    [q] = f.sql("SELECT id FROM approval WHERE status = 'open' AND gate IN ('stuck', 'question')")
    with f.c.app.state.flow.conn() as c:
        approvals.decide(c, f.c.app.state.flow.bus, "demo", q["id"], "answer", decider_kind="human", decider_id="alex", answer="a")


@pytest.mark.parametrize("ends", [crashes, draws_nothing, "no start"], ids=["crash", "no screen", "failed start"])
def test_nothing_starts_until_a_failed_try_is_stored(goes_on, ends):
    f = goes_on
    refuse_rows(f, "autopilot try failed")
    if ends == "no start":
        refuse_starts(f)
    else:
        f.script.on["designer"] = ends
    go_on(f)
    f.until(lambda: card(f)[0] == "moshpit waits for you", "the card says that nothing starts")
    go_on(f, 5)
    assert designers(f) == 1 and tries(f) == [] and gave_up(f) == []
    assert "cannot store a failed try" in card(f)[1] and card(f)[2] == "you"
    sql_now(f, "DROP TRIGGER no_row")
    go_on(f)  # as the tick does
    f.until(lambda: gave_up(f), "gave up")
    settled(f)
    assert gave_up(f) == [("design", 3)] and designers(f) == len(tries(f)) == 3  # none lost, none twice


def test_a_give_up_that_cannot_be_stored_is_on_the_card_and_starts_nothing(goes_on):
    f = goes_on
    refuse_rows(f, "autopilot gave up")
    f.script.on["designer"] = crashes
    go_on(f)
    f.until(lambda: card(f)[0] == "moshpit waits for you", "the card")
    go_on(f, 5)
    assert designers(f) == 3 and "The server log says why" in card(f)[1]
    sql_now(f, "DROP TRIGGER no_row")
    go_on(f)
    assert gave_up(f) == [("design", 3)] and card(f)[0] == "moshpit stopped trying"


def test_the_card_forgets_an_error_that_is_over(goes_on):
    f = goes_on
    refuse_rows(f, "autopilot try failed")
    f.script.on["designer"] = crashes
    go_on(f)
    f.until(lambda: "cannot store a failed try" in card(f)[1], "the card")
    settled(f)
    f.ok(f.post("/build/dispatcher/pause", {"reason": "wait"}))
    sql_now(f, "DROP TRIGGER no_row")
    go_on(f)  # the try is stored now; the pause holds the start
    assert len(tries(f)) == 1 and "dispatch is paused" in card(f)[1]
    f.ok(f.post("/build/dispatcher/resume", {"reason": "go"}))
    assert card(f)[0] == "moshpit goes on"
    sql_now(f, "ALTER TABLE phase RENAME TO phase_away")
    go_on(f)
    sql_now(f, "ALTER TABLE phase_away RENAME TO phase")
    assert "The next step failed" in card(f)[1]  # another error is not taken for the stored try


def test_a_persons_start_forgets_a_try_that_was_not_stored(goes_on):
    f = goes_on
    refuse_rows(f, "autopilot try failed")
    f.script.on["designer"] = crashes
    go_on(f)
    f.until(lambda: card(f)[0] == "moshpit waits for you", "the card")
    settled(f)
    release = busy_designer(f)
    f.ok(f.post("/design/start"), 201)
    sql_now(f, "DROP TRIGGER no_row")
    go_on(f)
    assert tries(f) == [] and designers(f) == 2
    release.set()


@pytest.mark.parametrize("drawn", [False, True], ids=["no screen", "screen"])
@pytest.mark.parametrize("how", ["ask", "ask_po"])
def test_a_designer_done_with_its_question_open_is_a_try_and_waits_for_the_answer(goes_on, how, drawn):
    f = goes_on
    f.c.app.state.runs.ask_wait_s = 0.01
    f.script.on["designer"] = asks_and_is_done(how, drawn)
    go_on(f)
    for n in range(1, 4):
        f.until(lambda: len(tries(f)) == n and not f.c.app.state.flow.live_run('demo', 'designer'), f"try {n}")
        settled(f)
        go_on(f, 5)
        assert designers(f) == n and gave_up(f) == []  # nothing starts while the question is open
        answer(f)
        go_on(f)
    f.until(lambda: gave_up(f), "gave up")
    assert set(tries(f)) == {OPEN_TRY}
    assert gave_up(f) == [("design", 3)] and designers(f) == 3 and gates(f) == []


@pytest.mark.parametrize("who", ["lead", "human"])
def test_the_card_says_who_has_to_answer(goes_on, who):
    f = goes_on
    f.c.app.state.runs.ask_wait_s = 0.01
    f.script.on["designer"] = asks_and_is_done("ask", False)
    go_on(f)
    f.until(lambda: tries(f), "a try")
    settled(f)
    sql_now(f, f"UPDATE approval SET mode = '{who}' WHERE gate = 'stuck'")
    out = card(f)
    assert out[2] == ("agents" if who == "lead" else "you")
    if who == "lead":
        assert out[:2] == ("The lead is deciding", "The designer's question waits for the lead.")


def test_a_question_that_blocks_nothing_holds_nothing(goes_on):
    f = goes_on

    async def goes_ahead(client, text, tools):
        await tools.ask_po("Which colour?", "c", ["red", "blue"], "red", False, "legal",
                           why="The colour decides the label.",
                           option_effects=["red: ship the red label.", "blue: ship the blue label."])
        await draws(client, text, tools)
        await tools.done("drawn", [])
    f.script.on["designer"] = goes_ahead
    go_on(f)
    f.until(lambda: gates(f), "the design gate")
    assert tries(f) == [] and designers(f) == 1


@pytest.mark.parametrize("then", ["message", "start"])
@pytest.mark.parametrize("ended", ["done", "restart"])
def test_a_turn_a_person_cut_stays_theirs(server, ended, then):
    client, f = server()
    release, held = threading.Event(), []

    async def works(c, text, tools):
        held.append(text)
        if ended == "done":
            await tools.done("nothing yet", [])
        await hold_open(release)
    f.script.on["designer"] = works
    with client:
        f.until(lambda: held, "the turn")
        f.ok(f.post(f"/runs/{f.c.app.state.flow.live_run('demo', 'designer')}/interrupt"), 202)
        release.set()
        if ended == "done":
            f.until(lambda: not f.c.app.state.flow.live_run("demo", "designer"), "the run is over")
        settled(f)
        go_on(f, 3)
        assert designers(f) == 1 and tries(f) == [] and "You cut the designer's turn" in card(f)[1]
        if ended == "restart" and then == "message":  # the run is up: a message is enough
            again = busy_designer(f)
            f.ok(f.post(f"/runs/{f.c.app.state.flow.live_run('demo', 'designer')}/messages", {"text": "go on"}), 202)
            assert "You cut" not in card(f)[1]
            again.set()
            return
    client, f = server()
    again = busy_designer(f)
    with client:
        settled(f)
        go_on(f, 3)
        assert designers(f) == 1 and "You cut the designer's turn" in card(f)[1]
        f.ok(f.post("/design/start"), 201)
        assert designers(f) == 2 and "You cut" not in card(f)[1]
        again.set()


def test_after_a_message_a_cut_turn_holds_nothing_any_more(goes_on):
    f = goes_on
    release, held = threading.Event(), []

    async def works(client, text, tools):
        held.append(text)
        if len(held) == 1:
            await hold_open(release)
    f.script.on["designer"] = works
    f.c.portal.call(f.c.app.state.flow.go_on)
    f.until(lambda: held, "the turn")
    run = f.c.app.state.flow.live_run("demo", "designer")
    f.ok(f.post(f"/runs/{run}/interrupt"), 202)
    release.set()
    f.until(lambda: "You cut the designer's turn" in card(f)[1], "held")
    f.ok(f.post(f"/runs/{run}/messages", {"text": "go on"}), 202)
    f.until(lambda: gave_up(f), "gave up")  # the turn after the message is a try, and the next designers start
    assert designers(f) == 3 and len(tries(f)) == 3


@pytest.mark.parametrize("what", ["full context", "cut while it writes the handoff note", "decision", "decision before the cut",
                                  "answer", "second interrupt"])
def test_only_a_person_frees_the_turn_they_cut(goes_on, what):
    """moshpit itself writes to the run after the cut: that is no go-ahead."""
    f = goes_on
    mgr = f.c.app.state.runs
    release, held, full = threading.Event(), [], ["context" in what or "handoff" in what]

    async def works(client, text, tools):
        held.append(text)
        part = 90 if full[0] else 10
        client.contexts = [{"totalTokens": part * 1000, "maxTokens": 100000, "percentage": part}]
        if what == "cut while it writes the handoff note" and len(held) == 2:
            await tools.handoff("half done")
        if len(held) == (2 if what.startswith("cut while") else 1):
            await hold_open(release)
    f.script.on["designer"] = works
    f.c.portal.call(f.c.app.state.flow.go_on)
    f.until(lambda: len(held) == (2 if what.startswith("cut while") else 1), "the turn")
    run = f.c.app.state.flow.live_run("demo", "designer")
    if what == "decision before the cut":
        f.c.portal.call(mgr.broadcast, "demo", "New decision D-1: blue.")
        f.until(lambda: mgr.outbox("demo", run), "queued")
    f.ok(f.post(f"/runs/{run}/interrupt"), 202)
    release.set()
    f.until(lambda: not mgr.live[("demo", run)].turn_active, "the cut turn is over")
    settled(f)
    if what == "decision":
        f.c.portal.call(mgr.broadcast, "demo", "New decision D-1: blue.")
    elif what == "second interrupt":  # of an idle run: it cuts nothing and takes nothing back
        f.ok(f.post(f"/runs/{run}/interrupt"), 202)
        f.c.portal.call(mgr.broadcast, "demo", "New decision D-1: blue.")
    elif what == "answer":
        f.c.portal.call(mgr.deliver, "demo", run, "Answer to your question: blue")
    if what in ("decision", "decision before the cut", "answer", "second interrupt"):
        f.until(lambda: len(held) == 2, "the message reached the run")  # it is not lost
    settled(f)
    go_on(f, 3)
    assert designers(f) == 1 and tries(f) == [] and "You cut the designer's turn" in card(f)[1]
    full[0] = False
    f.ok(f.post(f"/runs/{run}/messages", {"text": "go on"}), 202)
    f.until(lambda: gave_up(f), "the flow goes on after the person's message")


def cut_rows(f):
    return [r["action"] for r in f.sql("SELECT action FROM audit_event WHERE action IN ('cut a turn', 'went on after a cut turn')"
                                       " ORDER BY id")]


def cuts(f, run, how):
    mgr = f.c.app.state.runs
    f.c.portal.call(*((mgr.interrupt, "demo", run) if how == "interrupt" else (partial(mgr.redirect, person=True), "demo", run, "stop that")))


@pytest.mark.parametrize("how", ["interrupt", "redirect"])
@pytest.mark.parametrize("before", [True, False], ids=["cut before", "no cut before"])
def test_a_cut_that_fails_leaves_everything_as_it_was(goes_on, monkeypatch, before, how):
    f = goes_on
    mgr = f.c.app.state.runs
    doors, held = [threading.Event(), threading.Event()], []

    async def works(client, text, tools):
        held.append(text)
        if len(held) <= len(doors):
            await hold_open(doors[len(held) - 1])
    f.script.on["designer"] = works
    f.c.portal.call(f.c.app.state.flow.go_on)
    f.until(lambda: held, "the turn")
    run = f.c.app.state.flow.live_run("demo", "designer")
    if before:
        cuts(f, run, "interrupt")
        doors[0].set()
        f.until(lambda: not mgr.live[("demo", run)].turn_active, "the cut turn is over")
        f.c.portal.call(mgr.broadcast, "demo", "New decision D-1: blue.")  # moshpit wakes the run: the cut stands
        f.until(lambda: len(held) == 2, "the next turn")

    async def boom(handle):
        raise RuntimeError("no")
    with monkeypatch.context() as m:
        m.setattr(mgr.adapter, "interrupt", boom)
        with pytest.raises(RuntimeError):
            cuts(f, run, how)
    assert cut_rows(f) == (["cut a turn"] if before else [])
    for g in doors:
        g.set()
    if before:
        f.until(lambda: not mgr.live[("demo", run)].turn_active, "the turn is over")
        settled(f)
        go_on(f, 3)
        assert designers(f) == 1 and tries(f) == [] and "You cut the designer's turn" in card(f)[1]
    else:
        f.until(lambda: gave_up(f), "the flow goes on")
    assert cut_rows(f) == (["cut a turn"] if before else [])


@pytest.mark.parametrize("how", ["interrupt", "redirect"])
@pytest.mark.parametrize("ends", [("fails", "works"), ("works", "fails"), ("fails", "fails")], ids=" then ".join)
def test_of_two_cuts_at_once_one_that_works_is_enough(goes_on, monkeypatch, ends, how):
    """Two cuts of one turn overlap; `ends` says how the first and the second one end, in this order."""
    f = goes_on
    mgr = f.c.app.state.runs
    release, held = threading.Event(), []

    async def works(client, text, tools):
        held.append(text)
        if len(held) == 1:
            await hold_open(release)
    f.script.on["designer"] = works
    f.c.portal.call(f.c.app.state.flow.go_on)
    f.until(lambda: held, "the turn")
    run = f.c.app.state.flow.live_run("demo", "designer")

    async def both():
        doors = []

        async def on_its_way(handle):
            door = asyncio.get_running_loop().create_future()
            doors.append(door)
            await door
        with monkeypatch.context() as m:
            m.setattr(mgr.adapter, "interrupt", on_its_way)
            calls = []
            for one in (lambda: mgr.interrupt("demo", run),
                        lambda: mgr.interrupt("demo", run) if how == "interrupt" else mgr.redirect("demo", run, "stop that", person=True)):
                calls.append(asyncio.create_task(one()))
                while len(doors) < len(calls):
                    await asyncio.sleep(0)
            for door, call, end in zip(doors, calls, ends, strict=True):
                door.set_exception(RuntimeError("no")) if end == "fails" else door.set_result(None)
                await asyncio.wait([call])
        return [bool(c.exception()) for c in calls]
    assert f.c.portal.call(both) == [e == "fails" for e in ends]
    cut = "works" in ends
    assert cut_rows(f) == (["cut a turn"] if cut else [])
    release.set()
    if not cut or how == "redirect" and ends[1] == "works":  # nothing was cut, or the person's text goes out
        f.until(lambda: gave_up(f), "the flow goes on")
    else:
        settled(f)
        go_on(f, 3)
        assert designers(f) == 1 and tries(f) == [] and "You cut the designer's turn" in card(f)[1]


@pytest.mark.parametrize("works", [True, False], ids=["the cut works", "the cut fails"])
def test_a_run_that_ends_while_the_cut_is_on_its_way(goes_on, monkeypatch, works):
    f = goes_on
    mgr = f.c.app.state.runs
    release, held = threading.Event(), []

    async def is_done(client, text, tools):
        await tools.done("nothing yet", [])
        held.append(text)
        await hold_open(release)
    f.script.on["designer"] = is_done
    f.c.portal.call(f.c.app.state.flow.go_on)
    f.until(lambda: held, "the turn")
    run = f.c.app.state.flow.live_run("demo", "designer")

    async def late(handle):  # the adapter is the boundary: it answers only after the run is over
        release.set()
        while ("demo", run) in mgr.live or mgr.role_ending("demo", "designer"):
            await asyncio.sleep(0.01)
        await f.c.app.state.flow.go_on()
        assert len(held) == 1  # no next designer before it is known how the cut went
        if not works:
            raise RuntimeError("no")
    with monkeypatch.context() as m:
        m.setattr(mgr.adapter, "interrupt", late)
        if works:
            cuts(f, run, "interrupt")
        else:
            with pytest.raises(RuntimeError):
                cuts(f, run, "interrupt")
    settled(f)
    go_on(f, 3)
    if works:
        assert designers(f) == 1 and cut_rows(f) == ["cut a turn"] and "You cut the designer's turn" in card(f)[1]
    else:
        assert designers(f) > 1 and "You cut" not in card(f)[1]


def test_a_persons_request_for_changes_takes_back_their_cut(goes_on):
    f = goes_on
    release, held = threading.Event(), []

    async def works(client, text, tools):
        held.append(text)
        await draws(client, text, tools)
        if len(held) == 1:
            await hold_open(release)
    f.script.on["designer"] = works
    f.c.portal.call(f.c.app.state.flow.go_on)
    f.until(lambda: held, "the turn")
    f.ok(f.post(f"/runs/{f.c.app.state.flow.live_run('demo', 'designer')}/interrupt"), 202)
    release.set()
    settled(f)
    go_on(f)
    assert gates(f) == []
    f.ok(f.post("/design/request-changes", {"note": "bigger"}), 201)
    f.until(lambda: gates(f), "the design gate of the next version")


def test_a_list_question_holds_nothing(goes_on):
    f = goes_on

    async def goes_ahead(client, text, tools):
        await tools.ask_batch([{"question": "Which grid?", "why": "w", "suggested_answer": "a", "kind": "how"}])
        await draws(client, text, tools)
        await tools.done("drawn", [])
    f.script.on["designer"] = goes_ahead
    go_on(f)
    f.until(lambda: gates(f), "the design gate")
    assert f.sql("SELECT status FROM approval WHERE gate = 'stuck'")[0]["status"] == "open"
    assert tries(f) == [] and designers(f) == 1


def test_a_question_that_another_role_asked_first_holds_the_designer_too(goes_on):
    f = goes_on
    f.script.on["designer"] = asks_and_is_done("ask_po", False)
    architect = f.sql("SELECT r.id, r.agent_id FROM run r JOIN agent a ON a.id = r.agent_id WHERE a.role_id = 'architect'")[0]
    f.c.app.state.flow.ask_po("demo", architect["agent_id"], architect["id"], None, "architect", "Which colour?", "c",
                              ["red", "blue"], "red", False, None)
    go_on(f)
    f.until(lambda: tries(f), "a try")
    settled(f)
    go_on(f, 5)
    assert designers(f) == 1 and gave_up(f) == []
    answer(f)
    go_on(f)
    f.until(lambda: designers(f) == 2, "the next designer")


def test_a_redirect_that_the_ending_run_cannot_take_holds_too(goes_on):
    f = goes_on
    release, held = threading.Event(), []

    async def works(client, text, tools):
        await tools.done("nothing yet", [])
        held.append(text)
        await hold_open(release)
    f.script.on["designer"] = works
    f.c.portal.call(f.c.app.state.flow.go_on)
    f.until(lambda: held, "the turn")
    f.post(f"/runs/{f.c.app.state.flow.live_run('demo', 'designer')}/redirect", {"text": "stop that"})
    release.set()
    f.until(lambda: not f.c.app.state.flow.live_run("demo", "designer"), "the run is over")
    settled(f)
    go_on(f, 3)
    assert designers(f) == 1 and tries(f) == [] and "You cut the designer's turn" in card(f)[1]


def test_a_done_run_that_moshpit_closes_itself_counts_its_open_question(goes_on):
    f = goes_on
    mgr = f.c.app.state.runs
    mgr.ask_wait_s = mgr.done_grace = 0.01
    never = threading.Event()

    async def no_turn_end(client, text, tools):
        await asks_and_is_done("ask", False)(client, text, tools)
        await hold_open(never)
    f.script.on["designer"] = no_turn_end
    f.c.portal.call(f.c.app.state.flow.go_on)
    try:
        f.until(lambda: tries(f), "a try")
        assert tries(f) == [OPEN_TRY]
    finally:
        never.set()


def test_the_end_of_a_run_does_not_wait_for_another_runs_start(goes_on):
    f = goes_on
    mgr = f.c.app.state.runs
    crash, slow = threading.Event(), threading.Event()

    async def crashes_later(client, text, tools):
        await hold_open(crash)
        raise RuntimeError("the worker fell over")
    f.script.on["designer"] = crashes_later
    go_on(f)
    architect = f.sql("SELECT id FROM agent WHERE role_id = 'architect'")[0]["id"]
    for project, run in [k for k, lv in list(mgr.live.items()) if lv.agent_id == architect]:
        f.ok(f.post(f"/runs/{run}/stop"), 202)
        f.until(lambda: (project, run) not in mgr.live, "the architect is over")
    settled(f)
    sql_now(f, "UPDATE project SET max_parallel_agents = 9")
    mgr.global_cap = len(mgr.live)
    f.c.portal.call(mgr.start_phase_run, "demo", architect, "go")
    assert mgr.queue
    real, starting = mgr.adapter.start, []

    async def slow_start(spec, *a, **kw):
        starting.append(1)
        if len(starting) == 1:  # the architect's
            await hold_open(slow)
        return await real(spec, *a, **kw)
    mgr.adapter.start = slow_start
    mgr.global_cap = None  # room for both from now on; the crash is what wakes the queue
    crash.set()
    try:
        f.until(lambda: starting, "the other run starts slowly")
        f.c.portal.call(f.c.app.state.flow.go_on)
        f.until(lambda: designers(f) >= 2, "the next designer")
    finally:
        slow.set()


def test_screens_of_a_run_that_is_ending_count_when_a_person_switches_to_autonomous(flow, monkeypatch):
    monkeypatch.setattr(SWITCH, True)
    f = flow
    f.c.app.state.runs.db_retry_s = 0.05
    sql_now(f, "CREATE TRIGGER busy BEFORE UPDATE ON run WHEN NEW.status = 'failed' BEGIN INSERT INTO nowhere VALUES (1); END")

    async def draws_and_falls(client, text, tools):
        await draws(client, text, tools)
        raise RuntimeError("the worker fell over")
    f.script.on["designer"] = draws_and_falls
    f.ok(f.post("/design/start"), 201)
    f.until(lambda: not f.c.app.state.flow.live_run("demo", "designer"), "the designer has crashed")
    autonomous(f)
    sql_now(f, "DROP TRIGGER busy")
    f.until(lambda: gates(f), "the design gate")
    settled(f)
    assert designers(f) == 1


@pytest.mark.parametrize("first", ["no screen", "question"])
def test_the_whole_way_with_a_restart_ends_in_one_give_up(server, first):
    """A turn without a screen (or done with its question open), a run the restart cut (no try), a crash and a start that fails: three tries."""
    client, f = server()
    release, turns = threading.Event(), []

    async def nothing_then_long(c, text, tools):
        turns.append(1)
        if len(turns) == 2:
            await hold_open(release)
        elif first == "question":
            await asks_and_is_done("ask", False)(c, text, tools)
    f.c.app.state.runs.ask_wait_s = 0.01
    f.script.on["designer"] = nothing_then_long
    with client:
        if first == "question":
            f.until(lambda: tries(f), "the first try")
            settled(f)
            go_on(f, 3)
            assert designers(f) == 1
            answer(f)
            go_on(f)
        f.until(lambda: len(turns) == 2, "the second designer is at work")
        assert len(tries(f)) == 1 and designers(f) == 2
        assert card(f)[0] != "moshpit stopped trying"
    release.set()

    client, f = server()

    async def crash_then_no_login(c, text, tools):
        mgr = f.c.app.state.runs
        ok = mgr.adapter.check

        async def once(seat):
            mgr.adapter.check = ok  # the lead can start and be told
            return await refused(seat)
        mgr.auth_check, mgr.adapter.check = True, once
        raise RuntimeError("the worker fell over")
    f.script.on["designer"] = crash_then_no_login
    with client:
        f.until(lambda: gave_up(f), "gave up")
        settled(f)
        assert gave_up(f) == [("design", 3)]
        assert len(tries(f)) == 3 and designers(f) == 4  # the run the restart cut is no try
        assert card(f)[0] == "moshpit stopped trying" and card(f)[2] == "you"
        f.until(lambda: told(f), "the lead is told")
        assert len(told(f)) == 1

    client, f = server(tick_s=0.02)
    with client:  # a give-up lasts: neither a server start nor a tick tries again
        ticks(f)
        settled(f)
        assert designers(f) == 4 and len(gave_up(f)) == 1 and card(f)[0] == "moshpit stopped trying"


@pytest.mark.parametrize("hold", ["killed", "paused", "designer stopped", "turn cut"])
def test_the_card_does_not_say_moshpit_goes_on_while_nothing_will_start(goes_on, hold):
    f = goes_on
    assert card(f)[0] == "moshpit goes on"
    if hold == "killed":
        assert f.c.post("/v1/stop-all").status_code == 200
    elif hold == "paused":
        f.ok(f.post("/build/dispatcher/pause", {"reason": "wait"}))
    else:
        release = busy_designer(f)
        go_on(f)
        if hold == "turn cut":
            f.ok(f.post(f"/runs/{f.c.app.state.flow.live_run('demo', 'designer')}/interrupt"), 202)
        else:
            stop_designer(f)
        release.set()
    go_on(f)
    mgr = f.c.app.state.runs
    f.until(lambda: not mgr.role_busy("demo", "designer"), "the designer is not at work")
    f.until(lambda: card(f)[0] == "moshpit waits for you", "the card")
    says = {"killed": "Nothing starts until you start the lead", "paused": "dispatch is paused", "designer stopped": "waits until a person starts it",
            "turn cut": "You cut the designer's turn"}[hold]
    assert says in card(f)[1] and card(f)[2] == "you"
    before = designers(f)
    go_on(f)
    assert designers(f) == before


@pytest.fixture
def at_discovery_gate(tmp_path, repo, monkeypatch):
    """(f, id of the open Discovery gate) in an autonomous project where no run is left to end."""
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        monkeypatch.setattr(f, "decide", lambda aid: client.get(f"{f.p}/discovery"))  # the gate stays open
        monkeypatch.setattr(f, "phase", lambda: {"design": "active"})
        f.sign_discovery()
        aid = f.sql("SELECT id FROM approval WHERE project_id = 'demo' AND status = 'open'")[0]["id"]
        mgr = client.app.state.runs
        for project, run in list(mgr.live):
            client.portal.call(partial(mgr.stop, project, run, by_moshpit=True))
        f.until(lambda: not mgr.live, "no run is left")
        monkeypatch.setattr(SWITCH, True)
        autonomous(f)
        settled(f)
        assert designers(f) == 0
        yield f, aid


@pytest.mark.parametrize("who", ["person", "lead"])
def test_a_decision_on_a_gate_takes_the_next_step_at_once(at_discovery_gate, who):
    f, aid = at_discovery_gate
    f.script.on["designer"] = draws
    if who == "person":
        f.ok(f.post(f"/approvals/{aid}/decide", {"outcome": "approve", "seen": f.get("/discovery").json()["fingerprint"]}))
    else:
        f.c.portal.call(partial(f.c.app.state.gate_client.decide, aid, "approve", "fits", "A-01",
                                project_id="demo", seen=f.get("/discovery").json()["fingerprint"]))

    f.until(lambda: designers(f) == 1, "the designer")  # nobody calls go_on here
    settled(f)


def test_a_decision_and_the_tick_at_the_same_moment_start_one_run(at_discovery_gate):
    f, aid = at_discovery_gate
    release = threading.Event()

    async def slow(client, text, tools):
        await hold_open(release)

    f.script.on["designer"] = slow
    seen = f.get("/discovery").json()["fingerprint"]

    async def both():
        await f.c.app.state.gate_client.decide(aid, "approve", "fits", "A-01", project_id="demo", seen=seen)
        await f.c.app.state.flow.go_on()

    f.c.portal.call(both)
    f.until(lambda: designers(f) == 1, "the designer")
    settled(f)
    assert designers(f) == 1
    release.set()
