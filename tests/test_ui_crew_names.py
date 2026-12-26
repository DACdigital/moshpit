"""A long agent name stays on the screen of a phone: on the crew page and in the title of the agent dialog.

Skipped when playwright, a browser or ui/dist is missing."""

import pytest

from moshpit import db
from tests.test_ui_compare import DIST, browser  # noqa: F401 - the browser fixture
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_server import serve

# the longest name an agent can have (40), with spaces and with no place to break
NAMES = {"words": "Garage Gus Of The Northern Rehearsal Rm", "one-word": "W" * 40}


@pytest.fixture(scope="module")
def base_url(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("crew-names")
    seed_demo(tmp / "m.db", tmp / "repo")
    c = db.connect(tmp / "m.db")
    for aid, name in zip(("A-05", "A-07"), NAMES.values(), strict=True):
        c.execute("UPDATE agent SET stage_name = ? WHERE id = ?", (name, aid))
    c.commit()
    c.close()
    with serve(create_app(tmp / "m.db", ui_dist=DIST)) as base:
        yield base


@pytest.mark.parametrize("name", list(NAMES.values()), ids=list(NAMES))
def test_a_long_name_does_not_widen_the_crew_page_or_leave_the_dialog(browser, base_url, name):  # noqa: F811
    ctx = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
    page = ctx.new_page()
    try:
        page.goto(f"{base_url}#/p/{DEMO_ID}/crew")
        card = page.get_by_role("button", name=name)
        card.wait_for()
        assert page.evaluate("document.documentElement.scrollWidth") <= 390
        card.click()
        title = page.get_by_role("dialog").locator("h3")
        assert title.evaluate("e => e.scrollWidth <= e.clientWidth")
    finally:
        ctx.close()
