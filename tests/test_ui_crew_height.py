"""Every crew card on the Crew page and on the home page has the same height, whatever its state or its step text
says: a card whose step runs for several lines stands as tall as one with a short state, so the rows do not jump when
a text changes. The long texts are cut to their lines instead of growing the card, and nothing a person needs stays
unread: the whole name and the whole step are in the agent's dialog, and a card whose content needs more than the
reserved height - a failed Resume showing its error, for one - grows instead of cutting. Skipped when playwright, a
browser or ui/dist is missing (CI builds the UI and installs chromium)."""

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
HOME = f"/p/{DEMO_ID}"
CARDS = ".crewgrid .card"

# A step of several lines on a phone and on a desktop: the card of A-03 is the tall one of the page without a fix.
LONG_STEP = ("the run waits for the lead to say which database keeps the stock count, and whether the receipts of "
             "last week may be dropped once the count is in, before it touches the shelf labels")
# A name that wraps for more lines than a card shows: cut to two on the card, the whole of it in the dialog.
LONG_NAME = "W" * 60
# Wraps to two lines on the phone and on the desktop, so the error of a failed Resume is the content that does not
# fit the reserved height of the card: the card has to grow instead of cutting it.
TALL_NAME = "The agent whose run was cut short"
# The step that offers Resume, and what Resume shows when the agent has no interrupted run to take up again.
RESTART_STEP = "interrupted by restart"
RESUME_ERROR = "This agent has no run to resume"

# Agent -> (status, step) in the database: one runs with a short step, one waits with a step of several lines and one
# is stuck. Every other agent of the template stays as the seed left it. This is written after the server started,
# because at start the run manager puts every agent that is starting, running or waiting back to done or paused.
STATES = {
    "A-01": ("running", "checking the labels"),
    "A-03": ("waiting", LONG_STEP),
    "A-08": ("stuck", "needs help"),
}
# A paused agent whose step says restart offers Resume. A-04 gets the two-line name of TALL_NAME in resume_url, so
# the error of its failed Resume is the content that does not fit the reserved height.
RESUME_STATES = {**STATES, "A-04": ("paused", RESTART_STEP)}


def _serve(tmp_path, states, names):
    """Seed the demo project and serve the built UI with the states and the stage names given."""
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
            for aid, (status, step) in states.items():
                conn.execute("UPDATE agent SET status = ?, step = ?, started_at = ? WHERE project_id = ? AND id = ?",
                             (status, step, db.now(), DEMO_ID, aid))
            for aid, name in names.items():
                conn.execute("UPDATE agent SET stage_name = ? WHERE project_id = ? AND id = ?", (name, DEMO_ID, aid))
            conn.commit()
        finally:
            conn.close()
        yield base


@pytest.fixture
def crew_url(tmp_path):
    """The demo crew with a short state, a long state, a long name and the rest of the seed."""
    yield from _serve(tmp_path, STATES, {"A-07": LONG_NAME})


@pytest.fixture
def resume_url(tmp_path):
    """The crew with a paused A-04: its Resume fails, and its two-line name makes the error not fit the card."""
    yield from _serve(tmp_path, RESUME_STATES, {"A-04": TALL_NAME})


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


def _card(page, aid):
    return page.locator(CARDS, has_text=aid)


# What lies outside the text area of its card. The padding box is where a card clips, so a child past it is cut:
# the error of a failed Resume and the name of a two-line name are the instances this watches.
OUTSIDE = r"""() => {
  const out = [];
  for (const c of document.querySelectorAll('.crewgrid .card')) {
    const cs = getComputedStyle(c), cb = c.getBoundingClientRect();
    const top = cb.top + parseFloat(cs.borderTopWidth) + parseFloat(cs.paddingTop);
    const bottom = cb.bottom - parseFloat(cs.borderBottomWidth) - parseFloat(cs.paddingBottom);
    for (const el of c.querySelectorAll('*')) {
      const b = el.getBoundingClientRect();
      if (b.width === 0 && b.height === 0) continue;
      if (b.top < top - 0.5 || b.bottom > bottom + 0.5) {
        out.push((c.innerText.match(/A-\d\d/) || ['?'])[0] + ' ' + el.tagName + '.' + (el.getAttribute('class') || ''));
      }
    }
  }
  return out.slice(0, 8);
}"""

# The card of A-04 after its Resume failed: the error it shows, its name and its height against the text area.
GEOM = r"""(errText) => {
  const card = [...document.querySelectorAll('.crewgrid .card')].find((c) => c.innerText.includes('A-04'));
  const cs = getComputedStyle(card), cb = card.getBoundingClientRect();
  const top = cb.top + parseFloat(cs.borderTopWidth) + parseFloat(cs.paddingTop);
  const bottom = cb.bottom - parseFloat(cs.borderBottomWidth) - parseFloat(cs.paddingBottom);
  const err = [...card.querySelectorAll('div')].find((d) => d.childElementCount === 0 && d.textContent.includes(errText));
  return { cardHeight: cb.height, errFound: !!err,
           errInside: !!err && err.getBoundingClientRect().bottom <= bottom + 0.5,
           nameInside: card.querySelector('.nm').getBoundingClientRect().top >= top - 0.5 };
}"""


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
        line = _card(page, "A-03").locator(".ln").first
        assert line.evaluate("el => el.scrollHeight > el.clientHeight"), "the long step is not cut"
        assert page.evaluate(OUTSIDE) == [], "text lies outside its card"
    finally:
        close_page(page)


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])
def test_a_long_name_is_cut_and_the_dialog_shows_it_all(browser, crew_url, viewport):
    from playwright.sync_api import expect

    page = browser.new_page(viewport=viewport)
    page.goto(f"{crew_url}/#{CREW}")
    page.locator(CARDS).first.wait_for()
    try:
        # The name is a button on the crew page and a button is one atomic box: its cut sits on the button, two
        # lines and no more, whatever the name says.
        name = _card(page, "A-07").locator(".nm .open")
        box = name.evaluate("el => ({ h: el.getBoundingClientRect().height,"
                            " sh: el.scrollHeight, ch: el.clientHeight })")
        assert box["sh"] > box["ch"], "the long name is not cut"
        assert box["h"] <= 45, f"the name takes more than two lines: {box['h']}"
        _card(page, "A-07").click()
        dialog = page.get_by_role("dialog")
        expect(dialog.locator("h3")).to_contain_text(LONG_NAME)  # the whole name, where the cut one is not readable
    finally:
        close_page(page)


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])
def test_the_dialog_shows_the_whole_step(browser, crew_url, viewport):
    from playwright.sync_api import expect

    page = browser.new_page(viewport=viewport)
    page.goto(f"{crew_url}/#{CREW}")
    page.locator(CARDS).first.wait_for()
    try:
        _card(page, "A-03").click()
        dialog = page.get_by_role("dialog")
        expect(dialog).to_contain_text(LONG_STEP)  # the card shows two lines of it, the dialog all of it
    finally:
        close_page(page)


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])
def test_a_failed_resume_error_stays_inside_its_card(browser, resume_url, viewport):
    page = browser.new_page(viewport=viewport)
    page.goto(f"{resume_url}/#{CREW}")
    page.locator(CARDS).first.wait_for()
    try:
        # The seed runs belong to other agents: the Resume of A-04 finds no interrupted run to take up and fails.
        # Its error is shown on the card, and the card grows to keep it and the two-line name readable.
        _card(page, "A-04").get_by_role("button", name="Resume", exact=True).click()
        page.get_by_text(RESUME_ERROR).wait_for()
        geom = page.evaluate(GEOM, RESUME_ERROR)
        assert geom["errFound"], "the error of the failed Resume is not shown"
        assert geom["errInside"], "the error is cut: it lies past the text area of its card"
        assert geom["nameInside"], "the name is cut: it lies past the text area of its card"
        assert geom["cardHeight"] >= 200, f"the card lost its reserved height: {geom['cardHeight']}"
        assert page.evaluate(OUTSIDE) == [], "text lies outside its card"
    finally:
        close_page(page)


@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])
def test_the_home_grid_keeps_one_height_and_opens_the_agent(browser, crew_url, viewport):
    from playwright.sync_api import expect

    page = browser.new_page(viewport=viewport)
    page.goto(f"{crew_url}/#{HOME}")
    page.locator(CARDS).first.wait_for()
    try:
        cards = page.locator(CARDS)
        heights = [cards.nth(i).bounding_box()["height"] for i in range(cards.count())]
        assert max(heights) - min(heights) <= 1, f"home cards of different heights: {heights}"
        _card(page, "A-03").click()
        dialog = page.get_by_role("dialog")
        expect(dialog).to_contain_text(LONG_STEP)
    finally:
        close_page(page)