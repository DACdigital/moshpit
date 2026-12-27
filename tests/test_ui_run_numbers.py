"""The run page counts the run's tool calls and the tokens of its finished turns, and follows new events without a
reload. A run that has told no token numbers shows none.

Skipped when playwright, a browser or ui/dist is missing."""

import re
import socket
import threading
from pathlib import Path

import pytest

from moshpit import db
from moshpit.events import append_run_event
from moshpit.runs.manager import RunManager
from tests.test_ui_mobile import PHONE, browser  # noqa: F401  (the browser fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page, wait_for_frame
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
DESKTOP = {"width": 1280, "height": 900}
WIDTHS = pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])

USAGE = {"tokens_in": 1000, "tokens_out": 300, "cache_read": 40_000, "cache_write": 5000, "calls": 2}


def call(cid: str, out: int) -> dict:
    """The progress record of one model call in a running turn."""
    return {"event": "call_usage", "call": cid, "tokens_in": 500, "tokens_out": out, "cache_read": 20_000,
            "cache_write": 0}


# a turn whose numbers the runtime did not tell: the worker writes zeros
NOTHING = {"tokens_in": 0, "tokens_out": 0, "cache_read": None, "cache_write": None}

# run id -> (status, its events)
RUNS = {
    "R-live": ("running", [("tool_call", {"id": "a", "name": "Read"}), ("tool_result", {"id": "a", "text": "ok"}),
                           ("tool_call", {"id": "b", "name": "Bash"})]),
    "R-turns": ("finished", [("tool_call", {"id": "a", "name": "Read"}), ("usage", USAGE), ("usage", NOTHING),
                             ("usage", {"context_used": 0.4}), ("usage", {**USAGE, "cache_write": None})]),
    "R-silent": ("finished", [("assistant", {"text": "Done"}), ("usage", NOTHING)]),
    # a turn cut before its total: with no total, the calls' records do not count once the run is over
    "R-cut": ("interrupted", [("assistant", {"text": "Started"}), ("system", call("m1", 100))]),
}


@pytest.fixture
def server(tmp_path):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    path = tmp_path / "m.db"
    seed_demo(path, tmp_path / "repo")
    app = create_app(path, ui_dist=DIST)
    app.state.runs.stale_runs = lambda c, pid: {}  # the seeded runs stand for runs with a process behind them
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    until(lambda: srv.started, "the test server started")

    def add(rid: str, kind: str, payload: dict) -> None:
        """One event as a run writes it: stored, and sent to the open pages."""
        conn = db.connect(path)
        try:
            append_run_event(conn, app.state.bus, DEMO_ID, rid, kind, payload)
        finally:
            conn.close()

    # after the start: the recovery at startup marks a left-over running run interrupted
    conn = db.connect(path)
    try:
        agent = conn.execute("SELECT id FROM agent WHERE project_id = ? AND role_id = 'analyst' LIMIT 1",
                             (DEMO_ID,)).fetchone()["id"]
        for rid, (status, _) in RUNS.items():
            conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, started_at, created_at)"
                         " VALUES (?,?,?,?,'plan',?,?,?)", (DEMO_ID, rid, db.new_uid(), agent, status, db.now(), db.now()))
        conn.commit()
    finally:
        conn.close()
    for rid, (_, events) in RUNS.items():
        for kind, payload in events:
            add(rid, kind, payload)
    yield f"http://127.0.0.1:{port}", add
    srv.should_exit = True
    t.join(timeout=5)


def value(page, name: str):
    """The value beside a label in the run's facts."""
    return page.locator(f"dl.kv dt:text-is('{name}') + dd")


def open_run(browser, base: str, rid: str, viewport):
    ctx = browser.new_context(viewport=viewport)
    page = ctx.new_page()
    page.goto(f"{base}/#/p/{DEMO_ID}/runs/{rid}")
    page.locator(".runlog .ev").first.wait_for()
    wait_for_frame(page)
    return ctx, page


@WIDTHS
def test_the_numbers_of_a_working_run_grow_without_a_reload(server, browser, viewport):
    base, add = server
    ctx, page = open_run(browser, base, "R-live", viewport)

    def shows(name: str, text: str) -> None:
        value(page, name).filter(has_text=re.compile(f"^{re.escape(text)}$")).wait_for()

    try:
        shows("Tool calls", "2")
        shows("Model calls", "0")
        shows("Tokens", "not known yet")
        page.evaluate("window.sameDocument = true")
        add("R-live", "tool_call", {"id": "c", "name": "Edit"})
        shows("Tool calls", "3")
        add("R-live", "system", call("m1", 100))
        shows("Model calls", "1")
        shows("Tokens", "500 in · 100 out · 20k cache")
        add("R-live", "system", call("m1", 200))  # the same call again: its numbers are replaced
        add("R-live", "system", call("m2", 100))
        shows("Model calls", "2")
        shows("Tokens", "1k in · 300 out · 40k cache")
        page.get_by_text("A running turn counts what each model call has reported").wait_for()
        add("R-live", "usage", USAGE)  # the turn's own total takes the place of its calls
        shows("Tokens", "1k in · 300 out · 45k cache")
        shows("Model calls", "2")
        add("R-live", "system", call("m3", 100))
        shows("Model calls", "3")
        add("R-live", "turn_end", {})  # a turn that ended without a total
        shows("Model calls", "2")
        shows("Tokens", "1k in · 300 out · 45k cache")
        assert page.locator(".runlog .ev", has_text="call_usage").count() == 0
        assert page.evaluate("window.sameDocument") is True
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    finally:
        close_page(page)
        ctx.close()


@WIDTHS
def test_a_finished_run_adds_up_its_turns_and_shows_no_number_it_was_not_told(server, browser, viewport):
    base, _ = server
    cases = [("R-turns", "1", "4", "2k in · 600 out · 85k cache"), ("R-silent", "0", "no data", "no data"),
             ("R-cut", "0", "no data", "no data")]
    for rid, tools, calls, tokens in cases:
        ctx, page = open_run(browser, base, rid, viewport)
        try:
            value(page, "Tool calls").filter(has_text=tools).wait_for()
            assert value(page, "Model calls").text_content() == calls, rid
            assert value(page, "Tokens").text_content() == tokens, rid
            assert page.get_by_text("A running turn counts").count() == 0
        finally:
            close_page(page)
            ctx.close()


@WIDTHS
def test_the_run_list_says_that_a_working_run_shows_figures_so_far(server, browser, viewport, tmp_path):  # noqa: F811
    base, add = server
    page = browser.new_page(viewport=viewport)
    try:
        page.goto(f"{base}/#/p/{DEMO_ID}/runs")
        page.get_by_text("A working run shows its figures so far", exact=False).wait_for()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        conn = db.connect(tmp_path / "m.db")
        try:
            conn.execute("UPDATE run SET status = 'finished' WHERE project_id = ?", (DEMO_ID,))
            conn.commit()
        finally:
            conn.close()
        add("R-live", "system", {"event": "note"})  # any event makes the page read the list again
        page.get_by_text("A working run shows its figures so far").wait_for(state="detached")
    finally:
        close_page(page)


@pytest.mark.parametrize("state", ["waiting", "paused"])
def test_the_run_list_says_it_too_for_a_working_run_that_waits_or_is_paused(server, browser, monkeypatch, state):  # noqa: F811
    base, _ = server
    monkeypatch.setattr(RunManager, "run_state", lambda self, pid, run_id: state)
    page = browser.new_page(viewport=PHONE)
    try:
        page.goto(f"{base}/#/p/{DEMO_ID}/runs")
        page.get_by_text("A working run shows its figures so far", exact=False).wait_for()
    finally:
        close_page(page)
