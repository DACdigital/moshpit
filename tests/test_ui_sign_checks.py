"""Before signing, the sign card and the sign dialog show each failing check in plain words with the lines it flags;
the internal check id (owners_dates) never appears.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import shutil
import socket
import threading
from pathlib import Path

import pytest

from moshpit import db
from moshpit.flow import discovery
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
SIGN_CARD = "section.card.hi"  # the sign card; the closed-state card carries an aria-label instead
# One open decision line without an owner and a date: owners_dates fails and flags it, every other check passes.
OPEN_LINE = "OD-01 Pick a payment provider"
REQUIRED = [k for doc in (discovery.BRIEF, discovery.ARCHITECTURE) for k, (_, req) in doc.items() if req]
FILL = {k: "Written for the test." for k in REQUIRED}
FILL["current_state"] = "Greenfield: there is no existing system to replace."  # so the existing-system check passes


@pytest.fixture
def base_url(tmp_path):
    """The demo project served like in the other UI tests, with every required section complete and one open
    decision line that has no owner or date: the sign card has a failing check to show."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    path = tmp_path / "m.db"
    seed_demo(path, tmp_path / "repo")
    conn = db.connect(path)
    try:
        project = dict(conn.execute("SELECT * FROM project WHERE id = ?", (DEMO_ID,)).fetchone())
        for key in REQUIRED:
            discovery.update_section(conn, None, project, key, FILL[key], True, actor_type="human", actor_id="t")
        discovery.update_section(conn, None, project, "open_decisions", f"- {OPEN_LINE}", None,
                                 actor_type="human", actor_id="t")
    finally:
        conn.close()
    app = create_app(path, ui_dist=DIST)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    until(lambda: server.started, "the test server started", observe=lambda: f"started={server.started}")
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


def test_the_sign_card_shows_each_failing_check_in_plain_words_with_the_lines_it_flags(browser, base_url):
    page = browser.new_page()
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        card = page.locator(SIGN_CARD)
        card.get_by_text(OPEN_LINE).wait_for()  # the line the check flags is on the card, before signing
        text = card.inner_text()
        assert "owners dates" in text, f"the failing check is not named in plain words on the card: {text!r}"
        assert OPEN_LINE in text, f"the flagged line is not on the card: {text!r}"
        assert "owners_dates" not in text, f"the sign card shows an internal id: {text!r}"
    finally:
        close_page(page)


def test_the_sign_dialog_shows_each_failing_check_in_plain_words_with_the_lines_it_flags(browser, base_url):
    page = browser.new_page()
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        page.get_by_role("button", name="Sign it").click()  # opens the dialog; signing itself needs the OK button
        dialog = page.get_by_role("dialog")
        dialog.get_by_text(OPEN_LINE).wait_for()  # the line the check flags is in the dialog, before signing
        text = dialog.inner_text()
        assert "owners dates" in text, f"the failing check is not named in plain words in the dialog: {text!r}"
        assert OPEN_LINE in text, f"the flagged line is not in the dialog: {text!r}"
        assert "owners_dates" not in text, f"the sign dialog shows an internal id: {text!r}"
    finally:
        close_page(page)