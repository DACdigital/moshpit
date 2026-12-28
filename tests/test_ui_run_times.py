"""The run page shows when each step happened and how long it took, and pins what the agent does now while the run
is live. A step that runs over five minutes is warned about. Phone width must fit.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import datetime
import json
import re
import shutil
import threading
from pathlib import Path

import pytest

from moshpit import db
from moshpit.runs.manager import RunManager
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page, wait_for_frame
from tests.ui_server import serve
from tests.waiting import WAIT_S, until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
PHONE = {"width": 390, "height": 844}
DESKTOP = {"width": 1280, "height": 900}
RUNLOG = ".runlog"
NOWLINE = ".nowline"
DUR = re.compile(r"^(\d+s|\d+m( \d+s)?|\dh \dm)$")  # the duration format: "45s", "5m", "5m 5s", "1h 2m"


def _ts(seconds_ago: int, base: datetime.datetime | None = None) -> str:
    """An ISO timestamp `seconds_ago` before now, in the same format the database writes. `base` fixes the clock:
    every seeded timestamp then derives from one reading of it, so the gap between two of them is exactly the
    difference of their offsets. Two readings taken one after another can fall on two sides of a whole second, and
    the truncated gap between them comes out a second off."""
    now = base if base is not None else datetime.datetime.now(datetime.UTC)
    stamp = now - datetime.timedelta(seconds=seconds_ago)
    return stamp.isoformat(timespec="seconds")


def _add_run(conn, agent, rid: str, started_s: int, status: str, ended_s: int | None = None,
             base: datetime.datetime | None = None) -> None:
    conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, started_at, ended_at, created_at)"
                 " VALUES (?,?,?,?,?,?,?,?,?)",
                 (DEMO_ID, rid, db.new_uid(), agent, "plan", status, _ts(started_s, base),
                  _ts(ended_s, base) if ended_s is not None else None, _ts(started_s, base)))


def _add_event(conn, rid: str, seq: int, kind: str, payload: dict, seconds_ago: int, ts: str | None = None,
               base: datetime.datetime | None = None) -> None:
    stamp = ts if ts is not None else _ts(seconds_ago, base)
    conn.execute("INSERT INTO run_event (project_id, run_id, seq, uid, ts, kind, payload, created_at)"
                 " VALUES (?,?,?,?,?,?,?,?)",
                 (DEMO_ID, rid, seq, db.new_uid(), stamp, kind, json.dumps(payload), _ts(seconds_ago, base)))


def _seed_runs(conn, agent) -> None:
    """Eight runs with fixed timestamps, so the durations between steps are exact numbers a test can assert. One
    reading of the clock seeds them all, so a gap stays exact however the seed runs against the wall clock.

    R-times is live: 24 short steps 5 s apart, then a step that took 5 m 5 s (over five minutes, warned about),
    then a tool call, its result and the current step, which started 65 s ago.
    R-slow is live and stuck: its only step started more than five minutes ago.
    R-records is live and stuck behind plumbing records: a usage record, a rate-limit record, a queued message
    and a turn end all landed after its last real step.
    R-done finished a while ago: its steps and the run end are all in the past.
    R-broken is live with bad data: a timestamp that is not a date and one in the future, and a very long step.
    R-empty is live and has no events yet.
    R-kinds is live with one event of each label the log renders that R-times does not: a question, an error and
    the four plumbing kinds, so a phone test can measure every label.
    R-labels is live with the three labels that can outgrow the column: tool_call, tool_result and
    permission_request."""
    base = datetime.datetime.now(datetime.UTC)  # the one reading every seeded timestamp derives from
    _add_run(conn, agent, "R-times", 600, "running", base=base)
    for i in range(1, 25):
        _add_event(conn, "R-times", i, "assistant", {"text": f"Earlier message {i}"}, 540 - 5 * (i - 1), base=base)
    _add_event(conn, "R-times", 25, "tool_call", {"name": "bash", "input": {"command": "npm test"}}, 120, base=base)
    _add_event(conn, "R-times", 26, "tool_result", {"text": "all tests passed"}, 115, base=base)
    _add_event(conn, "R-times", 27, "assistant", {"text": "Writing the report"}, 65, base=base)
    _add_run(conn, agent, "R-slow", 700, "running", base=base)
    _add_event(conn, "R-slow", 1, "assistant", {"text": "Stuck on something long"}, 400, base=base)
    _add_run(conn, agent, "R-records", 700, "running", base=base)
    _add_event(conn, "R-records", 1, "assistant", {"text": "Stuck on something long"}, 400, base=base)
    _add_event(conn, "R-records", 2, "usage", {"context_used": 0.42}, 100, base=base)
    _add_event(conn, "R-records", 3, "rate_limit", {"status": "allowed"}, 60, base=base)
    _add_event(conn, "R-records", 4, "system",
               {"event": "message_queued", "id": "M-1", "text": "please hurry"}, 30, base=base)
    _add_event(conn, "R-records", 5, "turn_end", {"reason": "tool_use"}, 20, base=base)
    _add_run(conn, agent, "R-done", 900, "finished", ended_s=650, base=base)
    _add_event(conn, "R-done", 1, "assistant", {"text": "Working on it"}, 800, base=base)
    _add_event(conn, "R-done", 2, "assistant", {"text": "Done for today"}, 700, base=base)
    _add_run(conn, agent, "R-broken", 300, "running", base=base)
    _add_event(conn, "R-broken", 1, "assistant", {"text": "First step"}, 100, base=base)
    _add_event(conn, "R-broken", 2, "assistant", {"text": "A broken timestamp"}, 0, ts="not-a-date", base=base)
    _add_event(conn, "R-broken", 3, "assistant", {"text": "x" * 195 + "TAIL"}, -60, base=base)
    _add_run(conn, agent, "R-empty", 30, "running", base=base)
    _add_run(conn, agent, "R-kinds", 300, "running", base=base)
    _add_event(conn, "R-kinds", 1, "question", {"question": "Which report should it write first?"}, 250, base=base)
    _add_event(conn, "R-kinds", 2, "error", {"message": "the model dropped the connection"}, 200, base=base)
    _add_event(conn, "R-kinds", 3, "usage", {"context_used": 0.42}, 150, base=base)
    _add_event(conn, "R-kinds", 4, "rate_limit", {"status": "allowed"}, 100, base=base)
    _add_event(conn, "R-kinds", 5, "system",
               {"event": "message_queued", "id": "M-9", "text": "please hurry"}, 50, base=base)
    _add_event(conn, "R-kinds", 6, "turn_end", {"reason": "tool_use"}, 20, base=base)
    _add_run(conn, agent, "R-labels", 300, "running", base=base)
    _add_event(conn, "R-labels", 1, "tool_call", {"name": "bash", "input": {"command": "npm test"}}, 250, base=base)
    _add_event(conn, "R-labels", 2, "tool_result", {"text": "all tests passed"}, 200, base=base)
    _add_event(conn, "R-labels", 3, "permission_request",
               {"tool": "write_file", "path": "src/report.md", "reason": "outside the sandbox"}, 100, base=base)
    # a result whose call never arrived keeps its own row, so the tool_result label is measured too
    _add_event(conn, "R-labels", 4, "tool_result",
               {"id": "tu_x", "text": "a result with no call of its own"}, 50, base=base)


@pytest.fixture
def run_server(tmp_path):
    """The app on a local port with the seeded runs. Demo data goes into tmp_path, a scratch directory."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    path = tmp_path / "m.db"
    seed_demo(path, tmp_path / "repo")
    app = create_app(path, ui_dist=DIST)
    app.state.runs.stale_runs = lambda c, pid: {}  # the seeded runs stand for runs with a process behind them
    with serve(app) as base:
        # the runs go in after the app is built: the startup recovery marks leftover running runs interrupted
        conn = db.connect(path)
        try:
            agent = conn.execute("SELECT id FROM agent WHERE project_id = ? AND role_id = 'analyst' LIMIT 1",
                                 (DEMO_ID,)).fetchone()["id"]
            _seed_runs(conn, agent)
            conn.commit()
        finally:
            conn.close()
        yield base


@pytest.fixture(scope="module")
def browser():
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception:
            chrome = shutil.which("google-chrome") or shutil.which("chromium")
            if not chrome:
                pytest.skip("no browser for playwright")
            try:
                b = p.chromium.launch(executable_path=chrome)
            except Exception as e:
                pytest.skip(f"cannot start a browser: {e}")
        yield b
        b.close()


def open_run(browser, base_url, rid: str, viewport, *, mobile: bool):
    """Open one run page and wait until its log has rows and the frame around it is filled in."""
    ctx = browser.new_context(viewport=viewport, is_mobile=mobile, has_touch=mobile)
    page = ctx.new_page()
    page.goto(f"{base_url}/#/p/{DEMO_ID}/runs/{rid}")
    page.locator(f"{RUNLOG} .ev").first.wait_for()
    wait_for_frame(page)
    return ctx, page


def durations(page):
    return [page.locator(f"{RUNLOG} .ev").nth(i).locator(".d").text_content() for i in range(page.locator(f"{RUNLOG} .ev").count())]


def test_each_step_shows_its_time_and_its_duration_on_desktop(run_server, browser):
    ctx, page = open_run(browser, run_server, "R-times", DESKTOP, mobile=False)
    try:
        page.locator(f"{RUNLOG} .ev", has_text="Writing the report").wait_for()
        rows = page.locator(f"{RUNLOG} .ev")
        assert rows.count() == 26, "a call and its result share one row: 26 steps, 26 rows"
        # the time of the step, hour:minute:second, on every row
        for i in range(26):
            clock = rows.nth(i).locator(".clock").text_content()
            assert re.match(r"^\d{2}:\d{2}:\d{2}$", clock or ""), f"row {i} has no clock: {clock!r}"
        # the duration of a step is the gap to the next one; the seeded gaps are exact
        ds = durations(page)
        assert ds[0] == "5s" and ds[22] == "5s"
        assert ds[23] == "5m 5s", f"the long step shows its duration: {ds[23]!r}"
        assert ds[24] == "55s", f"the call's row runs through its result to the next step: {ds[24]!r}"
        # the last row of a live run is the step being worked on now: its duration keeps counting
        assert DUR.match(ds[25] or ""), f"the current step has a duration: {ds[25]!r}"
    finally:
        ctx.close()


def test_a_step_over_five_minutes_is_warned_about(run_server, browser):
    ctx, page = open_run(browser, run_server, "R-times", DESKTOP, mobile=False)
    try:
        page.locator(f"{RUNLOG} .ev", has_text="Earlier message 24").wait_for()
        long_row = page.locator(f"{RUNLOG} .ev").nth(23)
        assert "over" in (long_row.locator(".d").get_attribute("class") or ""), "a 5 m 5 s step is warned about"
        # a step below the limit is not
        assert "over" not in (page.locator(f"{RUNLOG} .ev").nth(25).locator(".d").get_attribute("class") or "")
    finally:
        ctx.close()


def test_the_pinned_line_shows_the_current_step_and_stays_above_the_log_while_it_scrolls(run_server, browser):
    ctx, page = open_run(browser, run_server, "R-times", DESKTOP, mobile=False)
    try:
        page.locator(f"{RUNLOG} .ev", has_text="Writing the report").wait_for()
        now = page.locator(NOWLINE)
        now.wait_for()
        text = now.text_content() or ""
        assert "Writing the report" in text, f"the line says what the agent does: {text!r}"
        assert "assistant" in text
        elapsed = now.locator(".el").text_content() or ""
        assert DUR.match(elapsed), f"the line shows the elapsed time: {elapsed!r}"
        assert "warn" not in (now.get_attribute("class") or ""), "65 s is not over five minutes"
        # pinned: it sits above the scrolling log and does not move when the log scrolls
        above = now.bounding_box()
        log = page.locator(RUNLOG).bounding_box()
        assert above["y"] + above["height"] <= log["y"] + 1, "the line is pinned above the log"
        page.evaluate(f"document.querySelector('{RUNLOG}').scrollTop = 99999")
        assert page.evaluate(f"document.querySelector('{RUNLOG}').scrollTop") > 0, "the log really scrolled"
        after = now.bounding_box()
        assert now.is_visible() and after["y"] == above["y"], "the line stays where it is while the log scrolls"
    finally:
        ctx.close()


def test_the_pinned_line_warns_when_the_current_step_runs_over_five_minutes(run_server, browser):
    ctx, page = open_run(browser, run_server, "R-slow", DESKTOP, mobile=False)
    try:
        now = page.locator(NOWLINE)
        now.wait_for()
        assert "warn" in (now.get_attribute("class") or ""), "a step of more than five minutes is warned about"
        text = now.text_content() or ""
        assert "Stuck on something long" in text
        elapsed = now.locator(".el").text_content() or ""
        assert re.match(r"^\d+m \d+s$", elapsed), f"the elapsed time is shown in minutes: {elapsed!r}"
    finally:
        ctx.close()


def test_a_finished_run_has_no_pinned_line_but_keeps_the_step_times(run_server, browser):
    ctx, page = open_run(browser, run_server, "R-done", DESKTOP, mobile=False)
    try:
        page.locator(f"{RUNLOG} .ev", has_text="Done for today").wait_for()
        assert page.locator(NOWLINE).count() == 0, "the run is not active: nothing is being done now"
        rows = page.locator(f"{RUNLOG} .ev")
        assert rows.count() == 2
        ds = durations(page)
        assert ds == ["1m 40s", "50s"], f"the last step ends with the run: {ds!r}"
        assert re.match(r"^\d{2}:\d{2}:\d{2}$", rows.nth(0).locator(".clock").text_content() or "")
    finally:
        ctx.close()


def test_the_run_page_fits_a_phone_with_times_and_durations(run_server, browser):
    ctx, page = open_run(browser, run_server, "R-times", PHONE, mobile=True)
    try:
        page.locator(f"{RUNLOG} .ev", has_text="Writing the report").wait_for()
        width = page.evaluate("[document.scrollingElement.scrollWidth, innerWidth]")
        assert width[0] <= width[1], f"the page scrolls sideways: {width[0]} > {width[1]}"
        assert page.locator(f"{RUNLOG} .ev .clock").count() == 26, "every step keeps its time on a phone"
        now = page.locator(NOWLINE)
        now.wait_for()
        box = now.locator(".el").bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= PHONE["width"] + 1, "the elapsed time is fully visible"
        last = page.locator(f"{RUNLOG} .ev").nth(25).locator(".t").bounding_box()
        assert last["x"] + last["width"] <= PHONE["width"] + 1, "the time column fits the phone"
    finally:
        ctx.close()


def test_broken_timestamps_and_long_text_stay_readable(run_server, browser):
    """Bad data puts no NaN and no negative number on the page, a long step stays readable in the pinned line and a
    live run without events still shows the line."""
    ctx, page = open_run(browser, run_server, "R-broken", DESKTOP, mobile=False)
    try:
        rows = page.locator(f"{RUNLOG} .ev")
        assert rows.count() == 3
        # a timestamp that is not a date shows no time and no duration
        assert rows.nth(1).locator(".clock").text_content() == ""
        assert rows.nth(0).locator(".d").count() == 0, "a step whose next timestamp is broken has no duration"
        assert rows.nth(1).locator(".d").count() == 0, "a step with a broken timestamp has no duration"
        # no broken number anywhere in the time column, and a timestamp in the future counts from zero
        for i in range(rows.count()):
            t = rows.nth(i).locator(".t").text_content() or ""
            assert "NaN" not in t and "-" not in t, f"row {i} shows a broken number: {t!r}"
        assert rows.nth(2).locator(".d").text_content() == "0s", "a step that started in the future is clamped to zero"
        # a very long step keeps its whole text in the DOM; the CSS ellipsis cuts it to one visible strip
        act = page.locator(NOWLINE).locator(".act")
        assert "TAIL" in (act.text_content() or ""), "the pinned line keeps the whole step in the DOM"
        styles = act.evaluate("el => { const s = getComputedStyle(el); return [s.textOverflow, s.overflow, s.whiteSpace] }")
        assert styles == ["ellipsis", "hidden", "nowrap"], f"the CSS cuts the long step to one strip: {styles!r}"
    finally:
        ctx.close()
    # a live run without any event yet: the line is there and says the log fills as the agent works
    ctx = browser.new_context(viewport=DESKTOP)
    page = ctx.new_page()
    try:
        page.goto(f"{run_server}/#/p/{DEMO_ID}/runs/R-empty")
        now = page.locator(NOWLINE)
        now.wait_for(timeout=WAIT_S * 1000)  # the usual wait (tests/waiting.py)
        assert "No output yet" in (now.text_content() or ""), "an empty live run says the log fills as the agent works"
    finally:
        ctx.close()


def test_the_pinned_line_goes_away_when_the_run_ends_while_the_page_is_open(run_server, browser, tmp_path):
    """The page refreshes the run while it is open: when the run finishes on the server, the line stops counting."""
    ctx, page = open_run(browser, run_server, "R-slow", DESKTOP, mobile=False)
    try:
        now = page.locator(NOWLINE)
        now.wait_for()
        # the run finishes on the server while the page stays open
        conn = db.connect(tmp_path / "m.db")
        try:
            conn.execute("UPDATE run SET status = 'finished', ended_at = ? WHERE id = 'R-slow'", (_ts(0),))
            conn.commit()
        finally:
            conn.close()
        now.wait_for(state="detached", timeout=WAIT_S * 1000)  # the usual wait (tests/waiting.py)
    finally:
        ctx.close()


def test_plumbing_records_do_not_become_the_current_step_or_restart_its_timer(run_server, browser):
    """Usage, rate-limit, queued-message and turn-end records are plumbing: they stay in the log, but the pinned
    line keeps showing the last real step and its timer keeps counting from that step."""
    ctx, page = open_run(browser, run_server, "R-records", DESKTOP, mobile=False)
    try:
        page.locator(f"{RUNLOG} .ev", has_text="please hurry").wait_for()
        rows = page.locator(f"{RUNLOG} .ev")
        assert rows.count() == 5, "the records stay in the log"
        for i in range(5):
            assert re.match(r"^\d{2}:\d{2}:\d{2}$", rows.nth(i).locator(".clock").text_content() or ""), f"row {i} has no clock"
        # the pinned line shows the stuck step, not the newest record
        now = page.locator(NOWLINE)
        text = now.text_content() or ""
        assert "Stuck on something long" in text, f"the line shows the last real step: {text!r}"
        assert "please hurry" not in text and "usage" not in text and "rate_limit" not in text and "turn" not in text
        # the stuck step is still over five minutes: the record did not restart its timer
        assert "warn" in (now.get_attribute("class") or ""), "the stuck step keeps its warning"
        assert re.match(r"^\d+m \d+s$", now.locator(".el").text_content() or ""), "the timer counts from the stuck step"
        # only the stuck step has a duration; a record has none
        assert "over" in (rows.nth(0).locator(".d").get_attribute("class") or ""), "the stuck step spans the records"
        for i in range(1, 5):
            assert rows.nth(i).locator(".d").count() == 0, f"record row {i} has no duration"
    finally:
        ctx.close()


@pytest.mark.parametrize("state", ["paused", "waiting", "queued"])
def test_a_held_run_shows_its_state_instead_of_a_working_warning(run_server, browser, state):
    """A run that is paused, waiting or queued shows that state in the line; no amber warning for a step it is not
    working on."""
    ctx = browser.new_context(viewport=DESKTOP)
    page = ctx.new_page()

    def hold(route):
        resp = route.fetch()
        body = json.loads(resp.body())
        body["state"] = state
        route.fulfill(status=200, headers={"content-type": "application/json"}, body=json.dumps(body))

    page.route(re.compile(r".*/v1/projects/[^/]+/runs/R-slow$"), hold)
    page.goto(f"{run_server}/#/p/{DEMO_ID}/runs/R-slow")
    page.locator(f"{RUNLOG} .ev").first.wait_for()
    try:
        now = page.locator(NOWLINE)
        now.wait_for()
        assert now.locator(".lbl").text_content() == state, f"the line names the held state: {state!r}"
        assert "warn" not in (now.get_attribute("class") or ""), f"a {state} run gets no amber warning"
        assert "Stuck on something long" in (now.text_content() or ""), "the last step is still shown"
    finally:
        close_page(page)
        ctx.close()


def test_the_ticking_duration_is_out_of_the_live_region(run_server, browser):
    """The log is announced politely; the duration that ticks every second is not part of it, or every reader hears
    it every second."""
    ctx, page = open_run(browser, run_server, "R-times", DESKTOP, mobile=False)
    try:
        page.locator(f"{RUNLOG} .ev", has_text="Writing the report").wait_for()
        assert page.locator(RUNLOG).get_attribute("aria-live") == "polite", "the log stays announced"
        rows = page.locator(f"{RUNLOG} .ev")
        last = rows.nth(rows.count() - 1).locator(".d")
        assert last.get_attribute("aria-hidden") == "true", "the ticking duration is hidden from the live region"
        assert rows.nth(0).locator(".d").get_attribute("aria-hidden") is None, "a finished step stays announced"
    finally:
        ctx.close()


def test_a_run_that_answers_slowly_still_loads_and_still_refreshes(run_server, browser):
    """A poll must not start while a run request is in flight: a new request discards the previous one, so against an
    answer slower than the poll interval every request would be discarded and the page would never load. A slow
    refresh that does land still updates the page."""
    ctx = browser.new_context(viewport=DESKTOP)
    page = ctx.new_page()
    mode = {"marker": False}

    def slow(route):
        threading.Event().wait(4.5)  # hold every answer past the 3 s poll interval
        resp = route.fetch()
        body = json.loads(resp.body())
        if mode["marker"]:
            body["events"] = [*body["events"], {"seq": 99, "ts": _ts(0), "kind": "assistant",
                                                "payload": {"text": "the refreshed marker"}}]
        route.fulfill(status=200, headers={"content-type": "application/json"}, body=json.dumps(body))

    page.route(re.compile(r".*/v1/projects/[^/]+/runs/R-slow$"), slow)
    try:
        page.goto(f"{run_server}/#/p/{DEMO_ID}/runs/R-slow")
        # the run page's loading state shows while the first answer is held; scoped to it because the page wait
        # keeps its own hidden "Loading the project" spinner in the DOM meanwhile
        page.locator(".spin", has_text="Tuning up").wait_for(timeout=WAIT_S * 1000)  # the usual wait (tests/waiting.py)
        page.locator(f"{RUNLOG} .ev").first.wait_for(timeout=WAIT_S * 1000)  # then the log shows: no poll killed the request; the usual wait (tests/waiting.py)
        mode["marker"] = True
        page.locator(f"{RUNLOG} .ev", has_text="the refreshed marker").wait_for(timeout=WAIT_S * 1000)  # the usual wait (tests/waiting.py)
    finally:
        close_page(page)
        ctx.close()


def test_a_failed_poll_keeps_the_run_page(run_server, browser):
    """One failed refresh changes nothing: the log, the pinned line and the message box stay. "Could not load the
    run" is only for a first load that failed."""
    ctx = browser.new_context(viewport=DESKTOP)
    page = ctx.new_page()
    aborted = []
    page.goto(f"{run_server}/#/p/{DEMO_ID}/runs/R-slow")
    page.locator(f"{RUNLOG} .ev").first.wait_for()

    def fail(route):
        aborted.append(1)
        route.abort()

    page.route(re.compile(r".*/v1/projects/[^/]+/runs/R-slow$"), fail)
    try:
        # the sync API runs a route handler only inside a playwright call: pump one per poll of the wait
        until(lambda: page.evaluate("1") == 1 and len(aborted) >= 2, "two polls failed",
              observe=lambda: len(aborted))
        assert page.locator("text=Could not load the run").count() == 0, "a failed refresh keeps the page it has"
        assert page.locator(f"{RUNLOG} .ev").count() == 1, "the log stays"
        assert page.locator(NOWLINE).count() == 1, "the pinned line stays"
        assert page.locator("#rm").is_visible(), "the message box stays"
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("injected,expected", [
    pytest.param(("state", "paused"), "paused", id="run-state-paused"),
    pytest.param(("state", "waiting"), "waiting", id="run-state-waiting"),
    pytest.param(("state", "queued"), "queued", id="run-state-queued"),
    pytest.param(("agent", "waiting", "idle"), "idle", id="agent-waiting-idle"),
    pytest.param(("agent", "paused", "waiting for the PO: sign the brief"), "waiting for the PO: sign the brief",
                 id="agent-paused-for-the-po"),
    pytest.param(("agent", "paused", None), "paused", id="agent-paused-no-step"),
])
def test_a_held_or_idle_run_names_its_state_and_stops_ticking(run_server, browser, tmp_path, injected, expected):
    """A held run — paused, waiting or queued, or live while its agent waits (idle, at a gate) or is paused (waiting
    for the PO) — is not working: the line names the state, never "Doing now", gets no amber warning, and neither the
    pinned elapsed time nor the last log row counts up."""
    ctx = browser.new_context(viewport=DESKTOP)
    page = ctx.new_page()
    try:
        if injected[0] == "state":
            value = injected[1]

            def hold(route):
                resp = route.fetch()
                body = json.loads(resp.body())
                body["state"] = value
                route.fulfill(status=200, headers={"content-type": "application/json"}, body=json.dumps(body))

            page.route(re.compile(r".*/v1/projects/[^/]+/runs/R-slow$"), hold)
        else:
            _, status, step = injected
            conn = db.connect(tmp_path / "m.db")
            try:
                aid = conn.execute("SELECT id FROM agent WHERE project_id = ? AND role_id = 'analyst' LIMIT 1",
                                   (DEMO_ID,)).fetchone()["id"]
                conn.execute("UPDATE agent SET status = ?, step = ? WHERE id = ?", (status, step, aid))
                conn.commit()
            finally:
                conn.close()
        page.goto(f"{run_server}/#/p/{DEMO_ID}/runs/R-slow")
        page.locator(f"{RUNLOG} .ev").first.wait_for()
        now = page.locator(NOWLINE)
        now.wait_for()
        # the agent's own status comes with the project detail, which can land after the run: wait for the held render
        until(lambda: now.locator(".lbl").text_content() == expected, "the line names the held state",
              observe=lambda: now.locator(".lbl").text_content())
        assert "warn" not in (now.get_attribute("class") or ""), "a held run gets no amber warning"
        assert page.locator(f"{RUNLOG} .d.over").count() == 0, "no row is amber on a held run"
        assert now.locator(".el").count() == 0, "the pinned elapsed time does not show"
        assert page.locator(f"{RUNLOG} .ev").last.locator(".d").count() == 0, "the last row does not count up"
        text = now.text_content()
        page.wait_for_timeout(2200)
        assert now.text_content() == text, "the line does not change while the run is held"
    finally:
        close_page(page)
        ctx.close()


def test_a_held_run_turns_no_row_amber(run_server, browser, tmp_path):
    """Held means no amber anywhere: a frozen step of a held run over five minutes keeps its duration but loses the
    warning colour."""
    conn = db.connect(tmp_path / "m.db")
    try:
        aid = conn.execute("SELECT id FROM agent WHERE project_id = ? AND role_id = 'analyst' LIMIT 1",
                           (DEMO_ID,)).fetchone()["id"]
        conn.execute("UPDATE agent SET status = 'paused', step = 'waiting for the PO: sign the brief' WHERE id = ?",
                     (aid,))
        conn.commit()
    finally:
        conn.close()
    ctx, page = open_run(browser, run_server, "R-times", DESKTOP, mobile=False)
    try:
        now = page.locator(NOWLINE)
        now.wait_for()
        # the held render waits on the project detail, which can land after the run
        until(lambda: now.locator(".lbl").text_content() == "waiting for the PO: sign the brief",
              "the held agent names itself", observe=lambda: now.locator(".lbl").text_content())
        assert page.locator(f"{RUNLOG} .d.over").count() == 0, "no row is amber on a held run"
        assert page.locator(f"{RUNLOG} .ev").nth(23).locator(".d").text_content() == "5m 5s", \
            "the frozen step keeps its duration"
        assert page.locator(f"{RUNLOG} .ev").last.locator(".d").count() == 0, "the last row does not count up"
    finally:
        ctx.close()


def test_a_working_run_still_ticks_and_turns_amber(run_server, browser):
    """The held treatment must not swallow a run that is working: a live run whose agent is not held counts up and a
    step over five minutes still turns amber, in the line and on its row."""
    ctx, page = open_run(browser, run_server, "R-slow", DESKTOP, mobile=False)
    try:
        now = page.locator(NOWLINE)
        now.wait_for()
        assert "warn" in (now.get_attribute("class") or ""), "a working run over five minutes still warns"
        assert page.locator(f"{RUNLOG} .d.over").count() == 1, "its step row is amber too"
        text = now.text_content()
        until(lambda: now.text_content() != text, "the elapsed time still counts", observe=lambda: now.text_content())
    finally:
        ctx.close()


def test_the_step_label_stays_on_one_line_and_off_the_text_on_a_phone(run_server, browser):
    """At phone width every label sits on one line and lies over no step text: the label column is wide enough for the
    longest label, so nothing breaks mid-word and nothing overlaps. Measured on the line boxes of the label text and
    on the ink the glyphs paint, over every label the log can render."""
    for rid in ("R-times", "R-kinds"):
        ctx, page = open_run(browser, run_server, rid, PHONE, mobile=True)
        try:
            rows = page.locator(f"{RUNLOG} .ev")
            for i in range(rows.count()):
                row = rows.nth(i)
                # each <wbr/> break opportunity paints a zero-width box of its own: count the line boxes of the
                # glyph rects only, so one visual line stays one line whatever the break points inside it
                lines, ink = row.locator(".k").evaluate(
                    "el => { const r = document.createRange(); r.selectNodeContents(el);"
                    " const rects = Array.from(r.getClientRects()).filter(c => c.width > 0 && c.height > 0);"
                    " return [new Set(rects.map(c => Math.round(c.top))).size, rects.length ? Math.max(...rects.map(c => c.right)) : 0]; }")
                assert lines == 1, f"{rid} row {i}: the label breaks onto {lines} lines"
                pre = row.locator("pre").bounding_box()
                assert ink <= pre["x"] + 1, (f"{rid} row {i}: the label lies over the step text"
                                             f" (ink ends at {ink}, text starts at {pre['x']})")
        finally:
            ctx.close()


@pytest.mark.parametrize("viewport,mobile", [
    pytest.param(PHONE, True, id="phone-390"),
    pytest.param({"width": 1440, "height": 900}, False, id="wide-1440"),
])
def test_the_labels_that_grow_fit_their_column_at_any_width(run_server, browser, viewport, mobile):
    """Every label that can outgrow the column fits it at phone and wide widths: the label does not scroll out of its
    track and its box lies over no step text. tool_call, tool_result and permission_request are the three; a label
    with an underscore breaks at the underscore instead of overflowing."""
    ctx, page = open_run(browser, run_server, "R-labels", viewport, mobile=mobile)
    try:
        rows = page.locator(f"{RUNLOG} .ev")
        seen = set()
        for i in range(rows.count()):
            row = rows.nth(i)
            kind = row.locator(".k").text_content()
            if kind not in ("tool_call", "tool_result", "permission_request"):
                continue
            seen.add(kind)
            scroll, client = row.locator(".k").evaluate("el => [el.scrollWidth, el.clientWidth]")
            assert scroll <= client, (f"{viewport['width']} px {kind}: the label overflows its column"
                                      f" (scrollWidth {scroll} > clientWidth {client})")
            box = row.locator(".k").bounding_box()
            pre = row.locator("pre").bounding_box()
            assert box["x"] + box["width"] <= pre["x"] + 1, (f"{viewport['width']} px {kind}: the label box lies over"
                                                             f" the step text (ends at {box['x'] + box['width']},"
                                                             f" text starts at {pre['x']})")
        assert seen == {"tool_call", "tool_result", "permission_request"}, f"the seeded labels did not render: {seen}"
    finally:
        ctx.close()


def test_a_failed_refresh_shows_not_updating_until_the_next_good_one(run_server, browser):
    """useAsync keeps the last error until the next success, so with data on screen a failed refresh marks the page
    stale: the log stays, the one-second timer stops, and the pinned line says "not updating" in place of the elapsed
    time. The next good refresh clears it and the clock runs again."""
    ctx = browser.new_context(viewport=DESKTOP)
    page = ctx.new_page()
    mode = {"fail": False}
    failed = []

    def fail_then_recover(route):
        if mode["fail"]:
            failed.append(1)
            route.abort()
        else:
            route.fulfill(response=route.fetch())

    page.goto(f"{run_server}/#/p/{DEMO_ID}/runs/R-slow")
    page.locator(f"{RUNLOG} .ev").first.wait_for()
    el = page.locator(f"{NOWLINE} .el")
    el.wait_for()
    assert DUR.match(el.text_content() or ""), "the elapsed time shows before the failures"
    page.route(re.compile(r".*/v1/projects/[^/]+/runs/R-slow$"), fail_then_recover)
    try:
        mode["fail"] = True
        # the sync API runs a route handler only inside a playwright call: pump one per poll of the wait
        until(lambda: page.evaluate("1") == 1 and len(failed) >= 2, "two refreshes failed",
              observe=lambda: len(failed))
        row_d = page.locator(f"{RUNLOG} .ev").last.locator(".d")
        assert row_d.count() == 1, "the last row still shows its duration"
        frozen = row_d.text_content()
        page.wait_for_timeout(2200)
        assert el.text_content() == "not updating", "the pinned line says the page is not updating"
        assert row_d.text_content() == frozen, "the timer stopped while the refreshes fail"
        assert page.locator(f"{RUNLOG} .ev").count() == 1, "the data stays"
        assert page.locator("text=Could not load the run").count() == 0, "a failed refresh shows no error box"
        mode["fail"] = False
        until(lambda: page.evaluate("1") == 1 and el.text_content() != "not updating", "the next good refresh",
              observe=lambda: el.text_content())
        assert DUR.match(el.text_content() or ""), "the elapsed time is back"
        ticking = el.text_content()
        until(lambda: el.text_content() != ticking, "the timer runs again", observe=lambda: el.text_content())
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_a_run_that_waits_for_a_message_is_idle_on_its_page_and_in_the_list(run_server, browser, tmp_path,
                                                                            monkeypatch, viewport):
    monkeypatch.setattr(RunManager, "run_state", lambda self, pid, run_id: "running" if run_id == "R-slow" else None)
    conn = db.connect(tmp_path / "m.db")
    try:
        conn.execute("UPDATE agent SET status = 'waiting', step = 'idle' WHERE project_id = ? AND role_id = 'analyst'",
                     (DEMO_ID,))
        conn.commit()
    finally:
        conn.close()
    page = browser.new_page(viewport=viewport)
    try:
        page.goto(f"{run_server}/#/p/{DEMO_ID}/runs/R-slow")
        page.locator("dt:text-is('State') + dd", has_text="idle").wait_for()
        page.goto(f"{run_server}/#/p/{DEMO_ID}/runs")
        page.get_by_role("row", name=re.compile("R-slow")).locator(".pill", has_text="idle").wait_for()
    finally:
        close_page(page)


def test_a_run_that_waits_for_the_po_still_says_what_it_waits_for(run_server, browser, tmp_path, monkeypatch):
    """A live run that asked the PO: the run is not paused itself, only its agent is, and the server says "paused" for
    it. The pinned line keeps the agent's step."""
    monkeypatch.setattr(RunManager, "run_state", lambda self, pid, run_id: "running" if run_id == "R-slow" else None)
    step = "waiting for the PO: sign the brief"
    conn = db.connect(tmp_path / "m.db")
    try:
        conn.execute("UPDATE agent SET status = 'paused', step = ? WHERE project_id = ? AND role_id = 'analyst'",
                     (step, DEMO_ID))
        conn.commit()
    finally:
        conn.close()
    page = browser.new_page(viewport=DESKTOP)
    try:
        page.goto(f"{run_server}/#/p/{DEMO_ID}/runs/R-slow")
        page.locator("dt:text-is('State') + dd", has_text="paused").wait_for()
        line = page.locator(f"{NOWLINE} .lbl")
        until(lambda: line.text_content() == step, "the line says what the run waits for", observe=line.text_content)
    finally:
        close_page(page)

