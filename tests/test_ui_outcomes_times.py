"""The "Ran ..." time of an outcome reads in the browser's time zone, like every other time on screen.
Skipped without playwright, a browser or ui/dist."""

import json
import socket
import threading

import pytest

from moshpit import db
from tests.test_ui_mobile import DIST, PHONE, browser  # noqa: F401  (browser is a fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.waiting import until

# A fixed instant, stored the way acceptance evidence stores it (db.now(): UTC with an offset).
RAN_AT = "2026-12-19T22:41:00+00:00"
# The browser runs in New York (UTC-5 in December): the instant reads 17:41 there, never 22:41.
TZ = "America/New_York"
DESKTOP = {"width": 1280, "height": 900}


def open_page_tz(browser, base_url, path, viewport, tz=TZ):
    """open_page of test_ui_mobile with a fixed browser time zone, which that helper cannot set."""
    mobile = viewport == PHONE
    ctx = browser.new_context(viewport=viewport, is_mobile=mobile, has_touch=mobile, timezone_id=tz)
    page = ctx.new_page()
    page.goto(f"{base_url}/#{path}")
    page.wait_for_selector("main.content *")
    page.wait_for_function("!document.querySelector('main.content .spin')")
    page.wait_for_timeout(400)
    return ctx, page


@pytest.fixture(scope="module")
def base_url(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("outcomes-times")
    seed_demo(tmp / "o.db", tmp / "repo")
    conn = db.connect(tmp / "o.db")
    try:
        conn.execute("INSERT INTO scenario_set (project_id, item_id, status, scenarios, uncovered, no_criteria,"
                     " note, path, approval_id, test_task_id, exempt, updated_at)"
                     " VALUES (?,?,?,?,'[]',0,NULL,NULL,NULL,'T-9','[]',?)",
                     (DEMO_ID, "R-1", "approved",
                      json.dumps([{"id": "S1", "title": "The cart totals", "covers": [1],
                                   "given": "a shop", "when": "an order runs", "then": "the totals pass"}]),
                      db.now()))
        conn.commit()
    finally:
        conn.close()
    # The evidence of one finished run, as acceptance.run writes it: the data dir is the database's folder.
    run_dir = tmp / "evidence" / DEMO_ID / "R-1" / "S1" / "run-1"
    run_dir.mkdir(parents=True)
    (run_dir / "result.json").write_text(json.dumps(
        {"outcome": "pass", "message": "", "task_id": "T-9", "ran_at": RAN_AT, "commit": "0" * 40}))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(tmp / "o.db", ui_dist=DIST), host="127.0.0.1", port=port,
                                           log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    until(lambda: server.started, "the test server started", observe=lambda: f"started={server.started}")
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    t.join(timeout=5)


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_the_run_time_reads_in_the_browsers_zone(browser, base_url, viewport):
    ctx, page = open_page_tz(browser, base_url, f"/p/{DEMO_ID}/outcomes/R-1", viewport)
    try:
        shown = page.locator("main.content").inner_text()
        assert "pass" in shown  # the evidence was found: the card shows a finished run, not "not run"
        assert "17:41" in shown and "19 Dec" in shown  # the New York reading of the fixed instant
        assert "22:41" not in shown and "2026-12-19" not in shown  # not the raw UTC text
        assert " for T-9" in shown  # the task stays named
    finally:
        ctx.close()
