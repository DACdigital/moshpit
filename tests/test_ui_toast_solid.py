"""The message box (toast) lies over the page, so its background has to be opaque in both themes: in the jacket theme
`--panel` is rgba(14,16,22,.34) and the page's denim shows through the error box. Both kinds are read — the error box
and the saved box — in both themes, at phone and at desktop width, because the two kinds take their background from
two different rules. The theme is set the way the app sets it, through the `bs-theme` key index.html reads before the
load, and every case asserts the attribute the app ended up with, so a case cannot pass on the wrong theme. Skipped
when playwright, a browser or ui/dist is missing."""

import pytest

from tests.test_ui_mobile import DIST, browser  # noqa: F401  (the browser fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import wait_for_frame
from tests.ui_server import serve

PHONE = {"width": 390, "height": 844}
DESKTOP = {"width": 1280, "height": 900}
STOPPED = "moshpit:stopped"  # the window event ui/src/api.ts calls STOPPED_EVENT: Shell turns it into a "Saved." box
BOXES = {"err": ".toast .errbox", "ok": ".toast .note"}  # ui/src/ui.tsx renders one or the other inside .toast
THEMES = ["jacket", "neon"]  # the two names index.html's inline script accepts in the hash and in `bs-theme`

# The background of one element as the browser computed it, and the alpha of its colour layer: rgb() has no alpha and
# is opaque, rgba() carries one. The error box stacks a red gradient over its base colour, so the base is the layer
# that decides whether the page shows through.
ALPHA = r"""(sel) => {
  const el = document.querySelector(sel);
  if (!el) return null;
  const value = getComputedStyle(el).backgroundColor;
  const parts = value.match(/[\d.]+/g) || [];
  return { value, alpha: parts.length > 3 ? parseFloat(parts[3]) : 1.0 };
}"""


@pytest.fixture
def app_server(tmp_path):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    seed_demo(tmp_path / "m.db", tmp_path / "repo")  # a scratch repository, never a worktree root
    with serve(create_app(tmp_path / "m.db", ui_dist=DIST)) as base:
        yield base


def open_box(browser, app_server, viewport, theme, kind):  # noqa: F811
    """A page booted in `theme` with the box of `kind` on the screen. The error box needs a stop that fails: Shell
    shows the error of the call, and the abort is the failure. The saved box needs the window event a save during a
    stop dispatches."""
    ctx = browser.new_context(viewport=viewport)
    ctx.add_init_script(f"try {{ localStorage.setItem('bs-theme', '{theme}'); }} catch (e) {{}}")
    page = ctx.new_page()
    page.goto(f"{app_server}/#/p/{DEMO_ID}")
    wait_for_frame(page)
    assert page.evaluate("() => document.documentElement.getAttribute('data-theme')") == theme
    if kind == "err":
        page.route("**/v1/stop-all", lambda route: route.abort())
        page.get_by_role("button", name="Kill the amps").click()  # waits for the overview to load and enable it
        page.get_by_role("button", name="Stop all runs").click()
    else:
        page.evaluate("([name, d]) => window.dispatchEvent(new CustomEvent(name, { detail: d }))",
                      [STOPPED, "run log"])
    page.locator(BOXES[kind]).wait_for()
    return ctx, page


@pytest.mark.parametrize("theme", THEMES, ids=["jacket", "neon"])
@pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])
@pytest.mark.parametrize("kind", ["err", "ok"], ids=["error-box", "saved-box"])
def test_the_toast_background_is_opaque_in_both_themes(browser, app_server, viewport, theme, kind):  # noqa: F811
    ctx, page = open_box(browser, app_server, viewport, theme, kind)
    try:
        read = page.evaluate(ALPHA, BOXES[kind])
        assert read is not None, f"no {BOXES[kind]} on the page"
        assert read["alpha"] == 1.0, f"the {kind} box shows the page through it in {theme}: {read['value']}"
    finally:
        ctx.close()
