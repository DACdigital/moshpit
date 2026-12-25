"""The run page counts the run's tool calls and the tokens of its finished turns, and follows new events without a
reload. A run that has told no token numbers shows none.

Skipped when playwright, a browser or ui/dist is missing."""

import socket
import threading
from pathlib import Path

import pytest

from moshpit import db
from moshpit.events import append_run_event
from tests.test_ui_mobile import PHONE, browser  # noqa: F401  (the browser fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page, wait_for_frame
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
DESKTOP = {"width": 1280, "height": 900}
WIDTHS = pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])

USAGE = {"tokens_in": 1000, "tokens_out": 300, "cache_read": 40_000, "cache_write": 5000}
# a turn whose numbers the runtime did not tell: the worker writes zeros
NOTHING = {"tokens_in": 0, "tokens_out": 0, "cache_read": None, "cache_write": None}

# run id -> (status, its events)
RUNS = {
    "R-live": ("running", [("tool_call", {"id": "a", "name": "Read"}), ("tool_result", {"id": "a", "text": "ok"}),
                           ("tool_call", {"id": "b", "name": "Bash"})]),
    "R-turns": ("finished", [("tool_call", {"id": "a", "name": "Read"}), ("usage", USAGE), ("usage", NOTHING),
                             ("usage", {"context_used": 0.4}), ("usage", {**USAGE, "cache_write": None})]),
    "R-silent": ("finished", [("assistant", {"text": "Done"}), ("usage", NOTHING)]),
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
    try:
        value(page, "Tool calls").filter(has_text="2").wait_for()
        assert value(page, "Tokens").text_content() == "not known yet"
        page.evaluate("window.sameDocument = true")
        add("R-live", "tool_call", {"id": "c", "name": "Edit"})
        value(page, "Tool calls").filter(has_text="3").wait_for()
        add("R-live", "usage", USAGE)
        value(page, "Tokens").filter(has_text="1k in · 300 out · 45k cache").wait_for()
        page.get_by_text("Tokens are added when a turn ends.").wait_for()
        assert page.evaluate("window.sameDocument") is True
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    finally:
        close_page(page)
        ctx.close()


@WIDTHS
def test_a_finished_run_adds_up_its_turns_and_shows_no_number_it_was_not_told(server, browser, viewport):
    base, _ = server
    for rid, calls, tokens in [("R-turns", "1", "2k in · 600 out · 85k cache"), ("R-silent", "0", "no data")]:
        ctx, page = open_run(browser, base, rid, viewport)
        try:
            value(page, "Tool calls").filter(has_text=calls).wait_for()
            assert value(page, "Tokens").text_content() == tokens, rid
            assert page.get_by_text("Tokens are added when a turn ends.").count() == 0
        finally:
            close_page(page)
            ctx.close()
