"""The run page shows when each step happened and how long it took, and pins what the agent does now while the run
is live. A step that runs over five minutes is warned about. Phone width must fit.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import datetime
import json
import re
import shutil
import socket
import threading
from pathlib import Path

import pytest

from moshpit import db
from tests.ui_demo import DEMO_ID, seed_demo
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
PHONE = {"width": 390, "height": 844}
DESKTOP = {"width": 1280, "height": 900}
RUNLOG = ".runlog"
NOWLINE = ".nowline"
DUR = re.compile(r"^(\d+s|\d+m( \d+s)?|\dh \dm)$")  # the duration format: "45s", "5m", "5m 5s", "1h 2m"


def _ts(seconds_ago: int) -> str:
    """An ISO timestamp `seconds_ago` before now, in the same format the database writes."""
    stamp = datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=seconds_ago)
    return stamp.isoformat(timespec="seconds")


def _add_run(conn, agent, rid: str, started_s: int, status: str, ended_s: int | None = None) -> None:
    conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, started_at, ended_at, created_at)"
                 " VALUES (?,?,?,?,?,?,?,?,?)",
                 (DEMO_ID, rid, db.new_uid(), agent, "plan", status, _ts(started_s),
                  _ts(ended_s) if ended_s is not None else None, _ts(started_s)))


def _add_event(conn, rid: str, seq: int, kind: str, payload: dict, seconds_ago: int, ts: str | None = None) -> None:
    stamp = ts if ts is not None else _ts(seconds_ago)
    conn.execute("INSERT INTO run_event (project_id, run_id, seq, uid, ts, kind, payload, created_at)"
                 " VALUES (?,?,?,?,?,?,?,?)",
                 (DEMO_ID, rid, seq, db.new_uid(), stamp, kind, json.dumps(payload), _ts(seconds_ago)))


def _seed_runs(conn, agent) -> None:
    """Five runs with fixed timestamps, so the durations between steps are exact numbers a test can assert.

    R-times is live: 24 short steps 5 s apart, then a step that took 5 m 5 s (over five minutes, warned about),
    then a tool call, its result and the current step, which started 65 s ago.
    R-slow is live and stuck: its only step started more than five minutes ago.
    R-done finished a while ago: its steps and the run end are all in the past.
    R-broken is live with bad data: a timestamp that is not a date and one in the future, and a very long step.
    R-empty is live and has no events yet."""
    _add_run(conn, agent, "R-times", 600, "running")
    for i in range(1, 25):
        _add_event(conn, "R-times", i, "assistant", {"text": f"Earlier message {i}"}, 540 - 5 * (i - 1))
    _add_event(conn, "R-times", 25, "tool_call", {"name": "bash", "input": {"command": "npm test"}}, 120)
    _add_event(conn, "R-times", 26, "tool_result", {"text": "all tests passed"}, 115)
    _add_event(conn, "R-times", 27, "assistant", {"text": "Writing the report"}, 65)
    _add_run(conn, agent, "R-slow", 700, "running")
    _add_event(conn, "R-slow", 1, "assistant", {"text": "Stuck on something long"}, 400)
    _add_run(conn, agent, "R-done", 900, "finished", ended_s=650)
    _add_event(conn, "R-done", 1, "assistant", {"text": "Working on it"}, 800)
    _add_event(conn, "R-done", 2, "assistant", {"text": "Done for today"}, 700)
    _add_run(conn, agent, "R-broken", 300, "running")
    _add_event(conn, "R-broken", 1, "assistant", {"text": "First step"}, 100)
    _add_event(conn, "R-broken", 2, "assistant", {"text": "A broken timestamp"}, 0, ts="not-a-date")
    _add_event(conn, "R-broken", 3, "assistant", {"text": "x" * 195 + "TAIL"}, -60)
    _add_run(conn, agent, "R-empty", 30, "running")


@pytest.fixture
def run_server(tmp_path):
    """The app on a local port with the three seeded runs. Demo data goes into tmp_path, a scratch directory."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    path = tmp_path / "m.db"
    seed_demo(path, tmp_path / "repo")
    app = create_app(path, ui_dist=DIST)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    until(lambda: server.started, "the test server started", observe=lambda: f"started={server.started}")
    # the runs go in after the app is built: the startup recovery marks leftover running runs interrupted
    conn = db.connect(path)
    try:
        agent = conn.execute("SELECT id FROM agent WHERE project_id = ? AND role_id = 'analyst' LIMIT 1",
                             (DEMO_ID,)).fetchone()["id"]
        _seed_runs(conn, agent)
        conn.commit()
    finally:
        conn.close()
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    t.join(timeout=5)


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
    """Open one run page and wait until its log has rows."""
    ctx = browser.new_context(viewport=viewport, is_mobile=mobile, has_touch=mobile)
    page = ctx.new_page()
    page.goto(f"{base_url}/#/p/{DEMO_ID}/runs/{rid}")
    page.locator(f"{RUNLOG} .ev").first.wait_for()
    return ctx, page


def durations(page):
    return [page.locator(f"{RUNLOG} .ev").nth(i).locator(".d").text_content() for i in range(page.locator(f"{RUNLOG} .ev").count())]


def test_each_step_shows_its_time_and_its_duration_on_desktop(run_server, browser):
    ctx, page = open_run(browser, run_server, "R-times", DESKTOP, mobile=False)
    try:
        page.locator(f"{RUNLOG} .ev", has_text="Writing the report").wait_for()
        rows = page.locator(f"{RUNLOG} .ev")
        assert rows.count() == 27, "every stored step is one row"
        # the time of the step, hour:minute:second, on every row
        for i in range(27):
            clock = rows.nth(i).locator(".clock").text_content()
            assert re.match(r"^\d{2}:\d{2}:\d{2}$", clock or ""), f"row {i} has no clock: {clock!r}"
        # the duration of a step is the gap to the next one; the seeded gaps are exact
        ds = durations(page)
        assert ds[0] == "5s" and ds[22] == "5s"
        assert ds[23] == "5m 5s", f"the long step shows its duration: {ds[23]!r}"
        assert ds[24] == "5s" and ds[25] == "50s"
        # the last row of a live run is the step being worked on now: its duration keeps counting
        assert DUR.match(ds[26] or ""), f"the current step has a duration: {ds[26]!r}"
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
        assert page.locator(f"{RUNLOG} .ev .clock").count() == 27, "every step keeps its time on a phone"
        now = page.locator(NOWLINE)
        now.wait_for()
        box = now.locator(".el").bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= PHONE["width"] + 1, "the elapsed time is fully visible"
        last = page.locator(f"{RUNLOG} .ev").nth(26).locator(".t").bounding_box()
        assert last["x"] + last["width"] <= PHONE["width"] + 1, "the time column fits the phone"
    finally:
        ctx.close()


def test_broken_timestamps_and_long_text_stay_readable(run_server, browser):
    """Bad data puts no NaN and no negative number on the page, a long step is cut in the pinned line and a live
    run without events still shows the line."""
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
        # a very long step is cut in the pinned line, so a phone sees the whole strip
        act = page.locator(NOWLINE).locator(".act").text_content() or ""
        assert act.endswith("…"), f"the pinned line truncates a long step: {act!r}"
        assert len(act) <= 110, f"the pinned line stays one short strip: {act!r}"
        assert "TAIL" not in act, "the cut end of a long step is not shown"
    finally:
        ctx.close()
    # a live run without any event yet: the line is there and says the log fills as the agent works
    ctx = browser.new_context(viewport=DESKTOP)
    page = ctx.new_page()
    try:
        page.goto(f"{run_server}/#/p/{DEMO_ID}/runs/R-empty")
        now = page.locator(NOWLINE)
        now.wait_for(timeout=15000)
        assert "No output yet" in (now.text_content() or ""), "an empty live run says the log fills as the agent works"
    finally:
        ctx.close()