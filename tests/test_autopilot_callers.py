"""Who makes the autonomous flow go on: a run end, a start that failed, the server start and the dispatcher's tick."""

import threading

import pytest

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


@pytest.fixture
def server(tmp_path, repo, monkeypatch):
    """`server(first)` starts a server on the same database; the first one also makes the project."""
    monkeypatch.setattr(SWITCH, True)

    def start(first=False, tick_s=0, **kw):
        client, f = make_api(tmp_path, repo, monkeypatch, existing_project=not first, dispatch_auto=bool(tick_s), **kw)
        client.app.state.flow.dispatcher.tick_s = tick_s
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
    advance(f)
    f.until(lambda: gates(f), "the design gate")
    settled(f)
    assert len(gates(f)) == 1 and designers(f) == 1


def test_a_crash_is_tried_again_until_moshpit_gives_up(goes_on):
    f = goes_on
    f.script.on["designer"] = crashes
    advance(f)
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
    advance(f)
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
    advance(f)
    f.until(lambda: not f.c.app.state.flow.live_run("demo", "designer"), "the designer has crashed")
    f.c.portal.call(f.c.app.state.flow.go_on)
    advance(f)
    assert designers(f) == 1
    sql_now(f, "DROP TRIGGER busy")
    f.until(lambda: gave_up(f), "gave up")
    settled(f)
    assert designers(f) == len(tries(f)) == 3


def refuse_rows(f, action):
    """Every audit row with this action fails, as on a broken database."""
    sql_now(f, f"CREATE TRIGGER no_row BEFORE INSERT ON audit_event WHEN NEW.action = '{action}'"
               " BEGIN SELECT RAISE(ABORT, 'boom'); END")


async def draws_nothing(client, text, tools):
    pass


def go_on(f, n=1):
    for _ in range(n):
        f.c.portal.call(f.c.app.state.flow.go_on)
        settled(f)


@pytest.mark.parametrize("ends", [crashes, draws_nothing, "no start"], ids=["crash", "no screen", "failed start"])
def test_nothing_starts_until_a_failed_try_is_stored(goes_on, ends):
    f = goes_on
    refuse_rows(f, "autopilot try failed")
    if ends == "no start":
        refuse_starts(f)
    else:
        f.script.on["designer"] = ends
    advance(f)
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
    advance(f)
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
    advance(f)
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
    advance(f)
    f.until(lambda: card(f)[0] == "moshpit waits for you", "the card")
    settled(f)
    release = busy_designer(f)
    f.ok(f.post("/design/start"), 201)
    sql_now(f, "DROP TRIGGER no_row")
    go_on(f)
    assert tries(f) == [] and designers(f) == 2
    release.set()


def test_the_whole_way_with_a_restart_ends_in_one_give_up(server):
    """A turn without a screen, a run the restart cut (no try), a crash and a start that fails: three tries."""
    client, f = server()
    release, turns = threading.Event(), []

    async def nothing_then_long(c, text, tools):
        turns.append(1)
        if len(turns) == 2:
            await hold_open(release)
    f.script.on["designer"] = nothing_then_long
    with client:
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
        advance(f)
        if hold == "turn cut":
            f.ok(f.post(f"/runs/{f.c.app.state.flow.live_run('demo', 'designer')}/interrupt"), 202)
        else:
            stop_designer(f)
        release.set()
    mgr = f.c.app.state.runs
    f.until(lambda: not mgr.role_busy("demo", "designer"), "the designer is not at work")
    f.until(lambda: card(f)[0] == "moshpit waits for you", "the card")
    says = {"killed": "Nothing starts until you start the lead", "paused": "dispatch is paused", "designer stopped": "waits until a person starts it",
            "turn cut": "The designer waits for a message"}[hold]
    assert says in card(f)[1] and card(f)[2] == "you"
    before = designers(f)
    advance(f)
    assert designers(f) == before
