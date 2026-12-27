"""The role band name must be readable where the role tag sits, in both themes.

The band sits next to the role chip on dark panels (the Discovery chat, the crew cards, the run tables) and on
light cards (the backstage passes). --card-text-2 is dark ink in the jacket theme, so a band that keeps the
card colour vanishes into the denim. The band takes the row colour instead. Skipped when playwright, a browser
or ui/dist is missing."""

import shutil
from pathlib import Path

import pytest

from moshpit import db
from moshpit.events import append_run_event
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_server import serve

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
THEMES = ("jacket", "neon")
MIN_RATIO = 4.5  # WCAG AA for normal text; 13px semibold is not large text


@pytest.fixture(scope="module")
def base_url(tmp_path_factory):
    """The demo project served once, with one analyst message so the chat shows a role tag and its band name."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("band")
    seed_demo(tmp / "m.db", tmp / "repo")
    conn = db.connect(tmp / "m.db")
    try:
        agent = conn.execute("SELECT id FROM agent WHERE project_id = ? AND role_id = 'analyst' LIMIT 1",
                             (DEMO_ID,)).fetchone()["id"]
        now = db.now()
        conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, started_at, created_at)"
                     " VALUES (?,?,?,?,'plan',?,?)", (DEMO_ID, "R-band", db.new_uid(), agent, now, now))
        conn.commit()
        app = create_app(tmp / "m.db", ui_dist=DIST)
        append_run_event(conn, app.state.bus, DEMO_ID, "R-band", "assistant",
                         {"text": "What should the checkout page do first?"})
    finally:
        conn.close()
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


# Every band the selector matches: its colour and the background actually painted behind it. Panels are
# semi-transparent, so the ancestor backgrounds are composited over each other, images ignored.
BAND = """(selector) => {
  // computed colours come back as "rgb(r, g, b)" or "rgba(r, g, b, a)": take what is inside the parentheses
  const nums = (s) => {
    const i = s.indexOf('('), j = s.indexOf(')');
    return i < 0 || j < 0 ? null : s.slice(i + 1, j).split(',').map((x) => parseFloat(x));
  };
  const measure = (band) => {
    const layers = [];
    for (let node = band; node; node = node.parentElement) {
      const parts = nums(getComputedStyle(node).backgroundColor);
      if (!parts) continue;
      const alpha = parts.length > 3 ? parts[3] : 1;
      if (alpha > 0) { layers.push([...parts.slice(0, 3), alpha]); if (alpha === 1) break; }
    }
    let [r, g, b] = layers.length ? layers[layers.length - 1].slice(0, 3) : [255, 255, 255];
    for (let i = layers.length - 2; i >= 0; i--) {
      const [lr, lg, lb, la] = layers[i];
      r = lr * la + r * (1 - la); g = lg * la + g * (1 - la); b = lb * la + g * (1 - la);
    }
    return { text: band.textContent.trim(), color: nums(getComputedStyle(band).color),
             bg: [Math.round(r), Math.round(g), Math.round(b)] };
  };
  const out = [];
  for (const band of document.querySelectorAll(selector)) out.push(measure(band));
  return out;
}"""


def _channel(c):
    c /= 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def contrast(fg, bg):
    def lum(rgb):
        r, g, b = (_channel(c) for c in rgb)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    hi, lo = sorted((lum(fg), lum(bg)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _readable(bands, theme):
    """Every band on the page must reach AA contrast against the colour actually painted behind it."""
    assert bands, f"{theme}: no band name on the page"
    for band in bands:
        assert band["text"], f"{theme}: a band has no text: {band}"
        ratio = contrast(band["color"], band["bg"])
        assert ratio >= MIN_RATIO, (
            f"{theme}: band {band['text']!r} is {ratio:.2f}:1 (text {band['color']} on {band['bg']})")


@pytest.mark.parametrize("theme", THEMES)
def test_band_name_is_readable_on_the_chat_panel(browser, base_url, theme):
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    ctx.add_init_script(f"localStorage.setItem('bs-theme', '{theme}')")
    try:
        page = ctx.new_page()
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        page.wait_for_selector("main.content *")
        page.wait_for_function("!document.querySelector('main.content .spin')")
        page.wait_for_selector(".msg .who .band")
        _readable(page.evaluate(BAND, ".msg .who .band"), theme)
    finally:
        ctx.close()


@pytest.mark.parametrize("theme", THEMES)
def test_band_name_is_readable_on_the_crew_cards(browser, base_url, theme):
    """The crew cards and the role cards carry the same band name on the dark panels of the crew page."""
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    ctx.add_init_script(f"localStorage.setItem('bs-theme', '{theme}')")
    try:
        page = ctx.new_page()
        page.goto(f"{base_url}/#/p/{DEMO_ID}/crew")
        page.wait_for_selector(".card.m .sub .band")
        _readable(page.evaluate(BAND, ".card.m .sub .band"), theme)
    finally:
        ctx.close()
