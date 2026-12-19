"""The Discovery stage line says who acts next, in the words the API gives (next.text).

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import shutil
import socket
import threading
from pathlib import Path

import pytest

from moshpit import db
from moshpit.flow import discovery
from tests.ui_demo import DEMO_ID, seed_demo
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
LINE = "[aria-label='Who acts next']"


@pytest.fixture
def app_url(tmp_path):
    """(base_url, set_state): set_state(**fields) changes the Discovery state of the demo project in the database."""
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
    conn = db.connect(path)

    def set_state(**fields):
        project = dict(conn.execute("SELECT * FROM project WHERE id = ?", (DEMO_ID,)).fetchone())
        discovery.set_state(conn, project, app.state.bus, **fields)

    yield f"http://127.0.0.1:{port}", set_state
    server.should_exit = True
    t.join(timeout=5)
    conn.close()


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


def test_the_stage_line_shows_the_next_actor_text_of_the_api(browser, app_url):
    base_url, set_state = app_url
    page = browser.new_page()
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        page.locator(LINE).get_by_text("Waiting for you: tell the analyst what you want to build").wait_for()
        set_state(stage="verdict", ba_ready=True, architect_ready=True, ba_challenged=True, architect_challenged=True,
                  lead_silent=True)
        page.reload()
        page.locator(LINE).get_by_text("Lead did not answer. Waiting for you: Send back or Sign").wait_for()
        set_state(stage="ready", verdict={"best": False, "summary": "s", "tradeoffs": []})
        page.reload()
        page.locator(LINE).get_by_text("Waiting for you: Send back or Sign", exact=True).wait_for()
        assert "sign the brief and the architecture" not in page.locator(LINE).inner_text()
    finally:
        page.close()
