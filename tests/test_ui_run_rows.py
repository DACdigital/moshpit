"""The run page shows one collapsed row per tool call: the call and its result in one row, opened by a click or
Enter, with a failed result visible without opening. A step still running over five minutes is warned about in text.
Phone width must fit.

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
TOOLROW = ".runlog .ev.toolrow"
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


def _add_event(conn, rid: str, seq: int, kind: str, payload: dict, seconds_ago: int) -> None:
    stamp = _ts(seconds_ago)
    conn.execute("INSERT INTO run_event (project_id, run_id, seq, uid, ts, kind, payload, created_at)"
                 " VALUES (?,?,?,?,?,?,?,?)",
                 (DEMO_ID, rid, seq, db.new_uid(), stamp, kind, json.dumps(payload), stamp))


def _seed_runs(conn, agent) -> None:
    """Two runs with fixed timestamps, so the rows and durations a test asserts are exact numbers.

    R-rows is live and covers the row shapes: an assistant step, a tool call with its result over several lines, a
    failed call whose result is an error, a result with no call of its own, and a call still running as the last
    event.
    R-warn is live and stuck: a call that ran over five minutes and finished, and a shell command started more than
    five minutes ago and still running — the two cases the long-step warning separates."""
    _add_run(conn, agent, "R-rows", 600, "running")
    _add_event(conn, "R-rows", 1, "assistant", {"text": "Starting work"}, 300)
    _add_event(conn, "R-rows", 2, "tool_call",
               {"id": "tu_1", "name": "bash", "input": {"command": "npm test"}}, 280)
    _add_event(conn, "R-rows", 3, "tool_result",
               {"id": "tu_1", "ok": True, "summary": "all tests passed\n23 suites, 412 tests, 0 failures\ncoverage 91%"}, 270)
    _add_event(conn, "R-rows", 4, "tool_call",
               {"id": "tu_2", "name": "bash", "input": {"command": "npm run deploy:prod"}}, 200)
    _add_event(conn, "R-rows", 5, "tool_result",
               {"id": "tu_2", "ok": False, "summary": "Error: command not found: deploymain"}, 195)
    _add_event(conn, "R-rows", 6, "tool_result",
               {"id": "tu_4", "ok": True, "summary": "a result with no call of its own"}, 100)
    _add_event(conn, "R-rows", 7, "tool_call",
               {"id": "tu_3", "name": "read_file", "input": {"path": "src/report.md"}}, 60)
    _add_run(conn, agent, "R-warn", 700, "running")
    _add_event(conn, "R-warn", 1, "assistant", {"text": "Deploying the build"}, 650)
    _add_event(conn, "R-warn", 2, "tool_call",
               {"id": "tu_8", "name": "bash", "input": {"command": "npm run build:long"}}, 620)
    _add_event(conn, "R-warn", 3, "tool_result",
               {"id": "tu_8", "ok": True, "summary": "built cleanly"}, 310)
    _add_event(conn, "R-warn", 4, "tool_call",
               {"id": "tu_9", "name": "bash", "input": {"command": "npm run deploy:prod"}}, 305)


@pytest.fixture
def run_server(tmp_path):
    """The app on a local port with the seeded runs. Demo data goes into tmp_path, a scratch directory."""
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


def test_one_row_per_tool_call_with_its_result_collapsed(run_server, browser):
    """A call and its result are one row, collapsed: the row shows the tool and a short result, and the rest of the
    result is not in the row until it is opened. A result with no call of its own stays its own row."""
    ctx, page = open_run(browser, run_server, "R-rows", DESKTOP, mobile=False)
    try:
        rows = page.locator(f"{RUNLOG} .ev")
        # 7 stored events, one call+result pair and one orphan result: 5 rows
        assert rows.count() == 5, f"the call and its result share one row: {rows.count()} rows"
        first_tool = page.locator(TOOLROW).first
        assert first_tool.get_attribute("aria-expanded") == "false", "the row starts collapsed"
        text = first_tool.text_content() or ""
        assert "bash" in text and "all tests passed" in text, f"the row shows the tool and a short result: {text!r}"
        assert "23 suites" not in text, "the rest of the result is not in the row while it is collapsed"
        assert first_tool.locator(".tool-res").count() == 0, "the full result is not rendered while collapsed"
        # the failed call is one row too, and its error is visible without opening
        failed = page.locator(TOOLROW).nth(1)
        failed_text = failed.text_content() or ""
        assert "Error: command not found: deploymain" in failed_text, \
            f"the error is visible without opening: {failed_text!r}"
        # a result with no call of its own is its own row, not swallowed
        stray = page.locator(f"{RUNLOG} .ev.tool_result")
        assert stray.count() == 1 and "a result with no call of its own" in (stray.first.text_content() or "")
    finally:
        ctx.close()


def test_click_opens_the_full_text_and_click_again_closes_it(run_server, browser):
    """Clicking a collapsed row opens the full input and result; clicking again closes it."""
    ctx, page = open_run(browser, run_server, "R-rows", DESKTOP, mobile=False)
    try:
        row = page.locator(TOOLROW).first
        row.click()
        assert row.get_attribute("aria-expanded") == "true", "the row is open after a click"
        opened = row.text_content() or ""
        assert "npm test" in opened, f"the opened row shows the call: {opened!r}"
        assert "23 suites, 412 tests, 0 failures" in opened and "coverage 91%" in opened, \
            f"the opened row shows the whole result: {opened!r}"
        res = row.locator(".tool-res")
        assert res.count() == 1 and res.is_visible()
        # the whole result is readable, wrapped over its lines
        lines = res.evaluate("""el => { const r = document.createRange(); r.selectNodeContents(el);
            return Array.from(r.getClientRects()).filter(c => c.width > 0 && c.height > 0).length; }""")
        assert lines >= 3, f"the result wraps over its lines: {lines} boxes"
        row.click()
        assert row.get_attribute("aria-expanded") == "false", "the row is closed after a second click"
        assert row.locator(".tool-res").count() == 0, "the full result is out of the row again"
    finally:
        ctx.close()


def test_enter_opens_the_row_and_space_opens_it_too(run_server, browser):
    """The row is a keyboard target: Enter opens it, Enter again closes it, and Space works as well."""
    ctx, page = open_run(browser, run_server, "R-rows", DESKTOP, mobile=False)
    try:
        row = page.locator(TOOLROW).first
        row.focus()
        page.keyboard.press("Enter")
        assert row.get_attribute("aria-expanded") == "true", "Enter opens the row"
        assert "23 suites" in (row.text_content() or "")
        page.keyboard.press("Enter")
        assert row.get_attribute("aria-expanded") == "false", "Enter closes the row again"
        page.keyboard.press(" ")
        assert row.get_attribute("aria-expanded") == "true", "Space opens the row too"
    finally:
        ctx.close()


def test_open_rows_stay_open_when_new_events_arrive(run_server, browser, tmp_path):
    """A row the person opened stays open while the run keeps working: new events land, the opened row does not
    close and its full text stays on the page."""
    ctx, page = open_run(browser, run_server, "R-rows", DESKTOP, mobile=False)
    try:
        row = page.locator(TOOLROW).first
        row.click()
        assert row.get_attribute("aria-expanded") == "true"
        # a new event lands in the run while the page is open; the page refreshes itself
        conn = db.connect(tmp_path / "m.db")
        try:
            _add_event(conn, "R-rows", 8, "assistant", {"text": "the agent moved on"}, 5)
            conn.commit()
        finally:
            conn.close()
        page.locator(f"{RUNLOG} .ev", has_text="the agent moved on").wait_for(timeout=15000)
        assert row.get_attribute("aria-expanded") == "true", "the opened row stays open"
        assert "23 suites, 412 tests, 0 failures" in (row.text_content() or ""), "its full text stays"
        assert page.locator(f"{RUNLOG} .ev").count() == 6, "the new event is its own row"
    finally:
        ctx.close()


def test_a_call_still_running_is_one_openable_row_with_a_ticking_duration(run_server, browser):
    """A call with no result yet — the command is still running — is one row: the call it shows, a duration that
    counts up, and the call's input once it is opened."""
    ctx, page = open_run(browser, run_server, "R-rows", DESKTOP, mobile=False)
    try:
        running = page.locator(TOOLROW).last
        text = running.text_content() or ""
        assert "read_file" in text and "src/report.md" in text, f"the running call shows itself: {text!r}"
        dur = running.locator(".d")
        assert DUR.match(dur.text_content() or ""), f"the duration counts: {dur.text_content()!r}"
        first = dur.text_content()
        page.wait_for_timeout(2200)
        assert dur.text_content() != first, "the duration of a running call keeps counting"
        running.click()
        assert running.get_attribute("aria-expanded") == "true"
        opened = running.text_content() or ""
        assert "src/report.md" in opened
        assert running.locator(".tool-res").count() == 0, "there is no result to show yet"
    finally:
        ctx.close()


def test_a_step_running_over_five_minutes_is_warned_about_in_text(run_server, browser):
    """A shell command still running after five minutes warns in text on its own row, next to the amber duration:
    the step may be stuck. A step below the limit shows no warning; a step that ran over the limit and finished
    keeps its amber duration but warns no more — only a step still running warns."""
    ctx, page = open_run(browser, run_server, "R-warn", DESKTOP, mobile=False)
    try:
        rows = page.locator(f"{RUNLOG} .ev")
        assert rows.count() == 3, "the assistant step, the finished long call and the running command"
        command = rows.last
        assert "deploy:prod" in (command.text_content() or ""), "the row is the running shell command"
        warn = command.locator(".wl")
        assert warn.count() == 1 and (warn.text_content() or "").strip() != "", \
            "the running command warns in text"
        assert "over" in (command.locator(".d").get_attribute("class") or ""), "its duration is amber too"
        # a step over the limit that has finished: amber history, no text warning
        finished = page.locator(f"{RUNLOG} .ev", has_text="built cleanly")
        assert finished.count() == 1, "the finished long call is its own row"
        assert "over" in (finished.locator(".d").get_attribute("class") or ""), "its duration is amber too"
        assert finished.locator(".wl").count() == 0, "a finished step warns no more: only a running step does"
        # the step below the limit shows no warning
        short = rows.first
        assert short.locator(".wl").count() == 0, "a step below five minutes is not warned about"
    finally:
        ctx.close()


def test_a_held_run_warns_no_row_even_when_a_step_is_old(run_server, browser, tmp_path):
    """Held means no warning anywhere: a run whose agent waits keeps its row, but the long-step text warning is off
    with the rest of the amber."""
    conn = db.connect(tmp_path / "m.db")
    try:
        aid = conn.execute("SELECT id FROM agent WHERE project_id = ? AND role_id = 'analyst' LIMIT 1",
                           (DEMO_ID,)).fetchone()["id"]
        conn.execute("UPDATE agent SET status = 'paused', step = 'waiting for the PO: sign the brief' WHERE id = ?",
                     (aid,))
        conn.commit()
    finally:
        conn.close()
    ctx, page = open_run(browser, run_server, "R-warn", DESKTOP, mobile=False)
    try:
        now = page.locator(".nowline")
        now.wait_for()
        until(lambda: now.locator(".lbl").text_content() == "waiting for the PO: sign the brief",
              "the held agent names itself", observe=lambda: now.locator(".lbl").text_content())
        assert page.locator(f"{RUNLOG} .wl").count() == 0, "a held run shows no long-step warning"
        assert page.locator(f"{RUNLOG} .d.over").count() == 0, "a held run turns no row amber"
    finally:
        ctx.close()


def test_a_failed_result_is_coloured_differently_from_a_passed_one(run_server, browser):
    """The failed call's preview is painted in the danger colour while a passed call's preview keeps the plain
    colour: the error is visible at a glance, without opening."""
    ctx, page = open_run(browser, run_server, "R-rows", DESKTOP, mobile=False)
    try:
        colors = page.evaluate("""() => {
            const rows = [...document.querySelectorAll('.runlog .ev.toolrow')];
            const probe = document.createElement('span');
            probe.style.color = 'var(--danger)';
            document.body.appendChild(probe);
            const danger = getComputedStyle(probe).color;
            probe.remove();
            return [...rows.map(r => {
                const bad = r.querySelector('.tool-sum .bad');
                return getComputedStyle(bad || r.querySelector('.tool-sum')).color;
            }), danger];
        }""")
        assert len(colors) >= 4, "the seeded rows rendered"
        ok_color, failed_color, danger = colors[0], colors[1], colors[-1]
        assert failed_color == danger, f"the failed preview is painted in the danger colour: {failed_color!r}"
        assert ok_color != danger, f"the passed preview keeps the plain colour: {ok_color!r}"
    finally:
        ctx.close()


@pytest.mark.parametrize("viewport,mobile", [
    pytest.param(PHONE, True, id="phone-390"),
    pytest.param(DESKTOP, False, id="desktop-1280"),
])
def test_tool_rows_fit_their_width_and_the_page_never_scrolls_sideways(run_server, browser, viewport, mobile):
    """At phone and desktop width the collapsed rows fit: the page does not scroll sideways, the preview stays one
    line, and an opened row wraps its result inside the row instead of pushing the page wide."""
    ctx, page = open_run(browser, run_server, "R-rows", viewport, mobile=mobile)
    try:
        page.locator(f"{RUNLOG} .ev", has_text="read_file").wait_for()
        width = page.evaluate("[document.scrollingElement.scrollWidth, innerWidth]")
        assert width[0] <= width[1], f"the page scrolls sideways: {width[0]} > {width[1]}"
        rows = page.locator(f"{RUNLOG} .ev.toolrow")
        assert rows.count() == 3, "the seeded calls rendered as rows"
        for i in range(rows.count()):
            row = rows.nth(i)
            box = row.bounding_box()
            assert box, f"row {i}: the row is on screen"
            if mobile:
                assert box["height"] >= 44, \
                    f"row {i}: a tool row is a tap target, at least 44 px tall on a phone: {box['height']}"
            sum_box = row.locator(".tool-sum").bounding_box()
            assert sum_box, f"row {i}: the preview is on screen"
            assert sum_box["x"] + sum_box["width"] <= viewport["width"] + 1, \
                f"row {i}: the preview box leaves the viewport"
            styles = row.locator(".tool-sum").evaluate(
                "el => { const s = getComputedStyle(el); return [s.whiteSpace, s.overflow, s.textOverflow] }"
            )
            assert styles == ["nowrap", "hidden", "ellipsis"], \
                f"row {i}: the collapsed preview is cut to one line: {styles!r}"
        # an opened row keeps its result inside the row: it wraps, it does not push the page wide
        page.locator(TOOLROW).first.click()
        page.locator(TOOLROW).first.locator(".tool-res").wait_for()
        width = page.evaluate("[document.scrollingElement.scrollWidth, innerWidth]")
        assert width[0] <= width[1], f"the opened row makes the page scroll sideways: {width[0]} > {width[1]}"
        res_box = page.locator(TOOLROW).first.locator(".tool-res").bounding_box()
        assert res_box["x"] + res_box["width"] <= viewport["width"] + 1, "the opened result stays inside the viewport"
    finally:
        ctx.close()


def test_a_very_long_result_opens_inside_the_row_not_beyond_it(run_server, browser, tmp_path):
    """A result far longer than one screen opens as a wrapped block inside the row: the page keeps its width and the
    text stays readable, truncated only at a generous cap."""
    ctx, page = open_run(browser, run_server, "R-rows", DESKTOP, mobile=False)
    try:
        conn = db.connect(tmp_path / "m.db")
        try:
            _add_event(conn, "R-rows", 9, "tool_call",
                       {"id": "tu_5", "name": "bash", "input": {"command": "cat the-long-log.txt"}}, 40)
            _add_event(conn, "R-rows", 10, "tool_result",
                       {"id": "tu_5", "ok": True, "summary": "LOG\n" + "a very long line of output\n" * 40}, 35)
            conn.commit()
        finally:
            conn.close()
        rows = page.locator(f"{RUNLOG} .ev")
        until(lambda: rows.count() == 6, "the new call and its result land as one row",
              observe=lambda: rows.count())
        row = page.locator(TOOLROW).last
        row.click()
        res = row.locator(".tool-res")
        res.wait_for()
        text = res.text_content() or ""
        assert "a very long line of output" in text, "the long result is in the opened row"
        wraps = res.evaluate("el => [el.scrollWidth, el.clientWidth, getComputedStyle(el).whiteSpace]")
        assert wraps[0] <= wraps[1] + 1, f"the result does not overflow its column: {wraps!r}"
        assert wraps[2] == "pre-wrap", f"the result wraps inside the row: {wraps!r}"
        width = page.evaluate("[document.scrollingElement.scrollWidth, innerWidth]")
        assert width[0] <= width[1], "the page still does not scroll sideways"
    finally:
        ctx.close()


def test_a_very_long_input_and_result_are_capped_inside_the_row(run_server, browser, tmp_path):
    """Huge input and result are capped, so one call cannot fill the page: the collapsed row shows the first line of
    the result capped, and the opened row shows a capped input and result, each ending in an ellipsis."""
    ctx, page = open_run(browser, run_server, "R-rows", DESKTOP, mobile=False)
    try:
        conn = db.connect(tmp_path / "m.db")
        try:
            _add_event(conn, "R-rows", 11, "tool_call",
                       {"id": "tu_6", "name": "bash", "input": {"command": "x" * 700}}, 40)
            _add_event(conn, "R-rows", 12, "tool_result",
                       {"id": "tu_6", "ok": True, "summary": "y" * 300 + "\n" + "z" * 5000}, 35)
            conn.commit()
        finally:
            conn.close()
        rows = page.locator(f"{RUNLOG} .ev")
        until(lambda: rows.count() == 6, "the new call and its result land as one row",
              observe=lambda: rows.count())
        row = page.locator(TOOLROW).last
        sum_text = row.locator(".tool-sum").text_content() or ""
        assert sum_text == "bash · " + "y" * 160 + "…", \
            f"the collapsed row shows the first line of the result, capped at 160: {sum_text[:30]!r} ({len(sum_text)} chars)"
        row.click()
        tin = row.locator(".tool-in")
        tin.wait_for()
        in_text = tin.text_content() or ""
        assert len(in_text) == 601 and in_text.endswith("…"), \
            f"the opened input is capped at 600 characters plus an ellipsis: {len(in_text)} chars"
        res_text = row.locator(".tool-res").text_content() or ""
        assert len(res_text) == 4001 and res_text.endswith("…"), \
            f"the opened result is capped at 4000 characters plus an ellipsis: {len(res_text)} chars"
        width = page.evaluate("[document.scrollingElement.scrollWidth, innerWidth]")
        assert width[0] <= width[1], "the page still does not scroll sideways"
    finally:
        ctx.close()