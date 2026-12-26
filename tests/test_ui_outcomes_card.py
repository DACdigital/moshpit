"""The scenario cards of an outcome, measured: no text over other text, and every count inside its box.
Skipped without playwright, a browser or ui/dist."""

import json
import socket
import threading

import pytest

from moshpit import db
from tests.test_ui_mobile import DIST, PHONE, browser  # noqa: F401  (browser is a fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page
from tests.waiting import until

DESKTOP = {"width": 1280, "height": 900}
TITLE = ("The cart totals stay right when a shopper changes the quantity, removes a line and applies two discount "
         "codes in the same visit, id order_total_recalculation_after_every_single_change_of_the_cart")
OUTPUT = "\n".join(f"line {i}: AssertionError: expected the total 120.00 but the page shows 100.00" for i in range(30))

# Each pair of pieces of text whose boxes cross, and each count whose text leaves its box. A range gives the box of
# the text itself, so a box that is too small or a column that is too narrow is seen.
MEASURE = """() => {
  const main = document.querySelector('main.content')
  const walk = document.createTreeWalker(main, NodeFilter.SHOW_TEXT)
  const texts = []
  for (let n = walk.nextNode(); n; n = walk.nextNode()) {
    if (!n.textContent.trim()) continue
    const r = document.createRange()
    r.selectNodeContents(n)
    for (const box of r.getClientRects()) texts.push({ n, box, text: n.textContent.slice(0, 40) })
  }
  const crossed = []
  for (let i = 0; i < texts.length; i++) for (let j = i + 1; j < texts.length; j++) {
    const a = texts[i].box, b = texts[j].box
    if (texts[i].n === texts[j].n) continue
    if (Math.min(a.right, b.right) - Math.max(a.left, b.left) > 1 && Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top) > 1)
      crossed.push([texts[i].text, texts[j].text])
  }
  const cut = []
  for (const badge of main.querySelectorAll('.totals > span')) {
    const r = document.createRange()
    r.selectNodeContents(badge)
    const t = r.getBoundingClientRect(), b = badge.getBoundingClientRect()
    if (t.left < b.left - 0.5 || t.right > b.right + 0.5 || t.top < b.top - 0.5 || t.bottom > b.bottom + 0.5)
      cut.push([badge.textContent, t.height, b.height])
  }
  const wide = [...main.querySelectorAll('.scenario .t, .scenario .verdict')].filter((e) => e.getBoundingClientRect().right > innerWidth)
  return { crossed, cut, wide: wide.length, scroll: document.documentElement.scrollWidth - innerWidth }
}"""


@pytest.fixture(scope="module")
def base_url(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("outcomes-card")
    seed_demo(tmp / "o.db", tmp / "repo")
    scenarios = [{"id": sid, "title": title, "covers": [1], "given": "a shop", "when": "an order runs",
                  "then": "the totals pass"} for sid, title in [("S1", "The cart totals"), ("S2", TITLE), ("S3", TITLE)]]
    conn = db.connect(tmp / "o.db")
    try:
        conn.execute("INSERT INTO scenario_set (project_id, item_id, status, scenarios, uncovered, no_criteria,"
                     " note, path, approval_id, test_task_id, exempt, updated_at)"
                     " VALUES (?,?,?,?,'[]',0,NULL,NULL,NULL,'T-9','[]',?)",
                     (DEMO_ID, "R-1", "approved", json.dumps(scenarios), db.now()))
        conn.commit()
    finally:
        conn.close()
    # S1 passed, S2 failed with a long output, S3 has not run
    for sid, outcome, message in [("S1", "pass", ""), ("S2", "fail", OUTPUT)]:
        run_dir = tmp / "evidence" / DEMO_ID / "R-1" / sid / "run-1"
        run_dir.mkdir(parents=True)
        (run_dir / "result.json").write_text(json.dumps(
            {"outcome": outcome, "message": message, "task_id": "T-9", "ran_at": db.now(), "commit": "0" * 40}))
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


@pytest.mark.parametrize("path", ["/outcomes/R-1", "/outcomes"], ids=["item", "all-items"])
@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_no_text_covers_other_text_and_each_count_is_inside_its_box(browser, base_url, viewport, path):
    mobile = viewport == PHONE
    ctx = browser.new_context(viewport=viewport, is_mobile=mobile, has_touch=mobile)
    page = ctx.new_page()
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}{path}")
        page.locator("main.content .totals").first.wait_for()
        if path != "/outcomes":
            page.locator(".scenario .fail-msg").wait_for()
        page.evaluate("document.fonts.ready")
        assert page.evaluate(MEASURE) == {"crossed": [], "cut": [], "wide": 0, "scroll": 0}
    finally:
        close_page(page)
        ctx.close()
