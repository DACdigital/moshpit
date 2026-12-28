"""Every crew card on the Crew page has the same height, whatever its state or its step text says: a card whose step
runs for several lines stands as tall as one with a short state, so the rows do not jump when a text changes. The
long step is cut to its lines instead of growing the card. Skipped when playwright, a browser or ui/dist is missing
(CI builds the UI and installs chromium)."""

import shutil
from pathlib import Path

import pytest

from moshpit import db
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page
from tests.ui_server import serve

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
PHONE = {"width": 390, "height": 844}
DESKTOP = {"width": 1280, "height": 900}
CREW = f"/p/{DEMO_ID}/crew"
CARDS = ".crewgrid .card"

# A step of several lines on a phone and on a desktop: the card of A-03 is the tall one of the page without a fix.
LONG_STEP = ("the run waits for the lead to say which database keeps the stock count, and whether the receipts of "
             "last week may be dropped once the count is in, before it touches the shelf labels")

# Agent -> (status, step) in the database: one runs with a short step, one waits with a step of several lines and one
# is stuck. Every other agent of the template stays as the seed left it. This is written after the server started,
# because at start the run manager puts every agent that is starting, running or waiting back to done or paused.
STATES = {
    "A-01": ("running", "checking the labels"),
    "A-03": ("waiting", LONG_STEP),
    "A-08": ("stuck", "needs help"),
}


def _serve(tmp_path):
    """Seed the demo project and serve the built UI with the states of STATES above."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    path = tmp_path / "m.db"
    seed_demo(path, tmp_path / "repo")
    # A task left in building or review is work the server takes up again at boot: it starts a run for it, and the run
    # then writes the state of its agent. Nothing on the crew page shows a task, so here they are all done.
    conn = db.connect(path)
    try:
        conn.execute("UPDATE task SET status = 'done' WHERE project_id = ?", (DEMO_ID,))
        conn.commit()
    finally:
        conn.close()
    with serve(create_app(path, ui_dist=DIST)) as base:
        conn = db.connect(path)
        try:
            for aid, (status, step) in STATES.items():
                conn.execute("UPDATE agent SET status = ?, step = ?, started_at = ? WHERE project_id = ? AND id = ?",
                             (status, step, db.now(), DEMO_ID, aid))
            conn.commit()
        finally:
            conn.close()
        yield base


@pytest.fixture
def crew_url(tmp_path):
    """The demo crew with a short state, a long state and the rest of the seed."""
    yield from _serve(tmp_path)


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


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])
def test_every_crew_card_has_the_same_height(browser, crew_url, viewport):
    page = browser.new_page(viewport=viewport)
    page.goto(f"{crew_url}/#{CREW}")
    page.locator(CARDS).first.wait_for()
    try:
        cards = page.locator(CARDS)
        heights = [cards.nth(i).bounding_box()["height"] for i in range(cards.count())]
        assert max(heights) - min(heights) <= 1, f"cards of different heights: {heights}"
        # The long step is cut to the lines a card shows: the card holds more text than it has room for.
        line = page.locator(CARDS, has_text="A-03").locator(".ln").first
        assert line.evaluate("el => el.scrollHeight > el.clientHeight"), "the long step is not cut"
    finally:
        close_page(page)