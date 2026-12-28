"""Before signing, the sign card and the sign dialog show each failing check in plain words with the lines it flags;
the internal check id (owners_dates) never appears.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import re
import shutil
from pathlib import Path

import pytest

from moshpit import db
from moshpit.flow import discovery
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page
from tests.ui_server import serve
from tests.waiting import WAIT_S

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
SIGN_CARD = "section.card.hi"  # the sign card; the closed-state card carries an aria-label instead
# One open decision line without an owner and a date: owners_dates fails and flags it, every other check passes.
OPEN_LINE = "OD-01 Pick a payment provider"
REQUIRED = [k for doc in (discovery.BRIEF, discovery.ARCHITECTURE) for k, (_, req) in doc.items() if req]
FILL = {k: "Written for the test." for k in REQUIRED}
FILL["current_state"] = "Greenfield: there is no existing system to replace."  # so the existing-system check passes


@pytest.fixture
def base_url(request, tmp_path):
    """The demo project served like in the other UI tests, with every required section complete and open
    decision lines that have no owner or date: the sign card has a failing check to show. An indirect
    parameter sets how many open lines to seed (default: the one OPEN_LINE names)."""
    n_lines = getattr(request, "param", 1)
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    path = tmp_path / "m.db"
    seed_demo(path, tmp_path / "repo")
    conn = db.connect(path)
    try:
        project = dict(conn.execute("SELECT * FROM project WHERE id = ?", (DEMO_ID,)).fetchone())
        for key in REQUIRED:
            discovery.update_section(conn, None, project, key, FILL[key], True, actor_type="human", actor_id="t")
        open_lines = (f"- {OPEN_LINE}" if n_lines == 1
                      else "\n".join(f"- OD-{i:03d} Pick a payment provider {i}" for i in range(1, n_lines + 1)))
        discovery.update_section(conn, None, project, "open_decisions", open_lines, None,
                                 actor_type="human", actor_id="t")
    finally:
        conn.close()
    app = create_app(path, ui_dist=DIST)
    with serve(app) as base:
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


@pytest.mark.parametrize("base_url", [150], indirect=True)
def test_the_sign_dialog_keeps_the_ok_button_reachable_with_150_flagged_lines(browser, base_url):
    """150 flagged lines must not push the OK button past the screen: the dialog keeps its own scroll inside
    the viewport (desktop 1280x800) and the button stays clickable."""
    page = browser.new_page(viewport={"width": 1280, "height": 800})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        page.get_by_role("button", name="Sign it").click()  # opens the dialog
        dialog = page.get_by_role("dialog")
        dialog.get_by_text("OD-150 Pick a payment provider 150").wait_for()  # every flagged line is rendered
        box = dialog.bounding_box()
        assert box is not None and box["y"] >= 0 and box["y"] + box["height"] <= 800, \
            f"the dialog grows past the viewport: {box}"
        dialog.get_by_role("button", name="Raise the pass").click(timeout=WAIT_S * 1000)  # reachable through the scroll; the usual wait (tests/waiting.py)
    finally:
        close_page(page)

def test_the_sign_card_and_the_pass_cut_a_long_summary(browser, base_url, tmp_path):
    conn = db.connect(tmp_path / "m.db")
    project = dict(conn.execute("SELECT * FROM project WHERE id = ?", (DEMO_ID,)).fetchone())
    discovery.set_state(conn, project, None, stage="ready", verdict={"best": False, "summary": "y" * 4000})
    conn.close()
    page = browser.new_page()
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        note = page.get_by_text(re.compile(r"^The lead says not yet: y"))
        # the page wait mounts the page hidden until the project is drawn, and inner_text of a hidden element
        # is empty: wait for the shown note before reading its text
        note.wait_for()
        assert note.inner_text().count("y" * 300) == 1 and "y" * 301 not in note.inner_text()
        page.get_by_role("button", name="Sign anyway").click()
        page.get_by_role("dialog").get_by_role("button", name="Raise the pass").click()
        page.get_by_role("button", name="Open Architecture first").wait_for()  # raised: it is signed on this page
        page.goto(f"{base_url}/#/p/{DEMO_ID}/approvals")
        card = page.get_by_text(re.compile(r"^Override: the last verdict is not yet\."))
        assert "y" * 300 in card.inner_text() and "y" * 301 not in card.inner_text()
    finally:
        close_page(page)


def test_during_a_fix_round_the_sign_button_says_anyway(browser, base_url, tmp_path):
    conn = db.connect(tmp_path / "m.db")
    project = dict(conn.execute("SELECT * FROM project WHERE id = ?", (DEMO_ID,)).fetchone())
    discovery.set_state(conn, project, None, stage="working", verdict={"best": False, "summary": "Too wide."})
    conn.close()
    page = browser.new_page()
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        page.get_by_role("button", name="Sign anyway").wait_for()
    finally:
        close_page(page)


def test_signing_without_a_ready_verdict_is_marked_as_an_override_in_the_dialog_and_on_the_pass(browser, base_url):
    page = browser.new_page()
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        page.get_by_role("button", name="Sign it").click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_text("It is an override: no verdict yet.").wait_for()
        dialog.get_by_role("button", name="Raise the pass").click()
        page.get_by_role("button", name="Open Architecture first").wait_for()  # raised: it is signed on this page
        page.goto(f"{base_url}/#/p/{DEMO_ID}/approvals")
        # the pass, in Approvals: its text starts with the mark. A plain string would also match the closing dialog.
        page.get_by_text(re.compile(r"^Override: no verdict yet\.")).wait_for()
    finally:
        close_page(page)
