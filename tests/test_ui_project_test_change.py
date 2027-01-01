"""The cards of a change of the project's own test files, in a real browser, on a phone and on a desktop: what the
person reads when they order it and again when they merge it.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import os

import pytest

from moshpit.api import create_app
from tests.scenario_change_env import QUOTE, UI, WHY
from tests.test_acceptance_earlier import two_items  # noqa: F401 - the fixture it needs
from tests.test_project_test_change import NAME, SAYS, build, order, p, request, spec  # noqa: F401 - the fixture
from tests.test_ui_acceptance_giveup import DESKTOP, PHONE, open_page
from tests.test_ui_sign_checks import DIST, browser  # noqa: F401  (fixture)
from tests.ui_server import serve


def shoot(page, card, path):
    """The whole card: in a window tall enough that no bar of the page covers it."""
    size = page.viewport_size
    page.set_viewport_size({"width": size["width"], "height": 2400})
    card.screenshot(path=path)
    page.set_viewport_size(size)


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_a_person_reads_a_change_of_project_tests(browser, p, viewport):  # noqa: F811
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    f = p
    spec(f, SAYS)
    out = order(f, by="lead", source="spec")  # a supervised project: a person decides
    with serve(create_app(f.c.app.state.db_path, ui_dist=DIST)) as base:
        ctx, page = open_page(browser, base, "/p/demo", viewport)
        try:
            card = page.get_by_role("article", name=f"Scenario change: May the project's tests change with T-1? {NAME}")
            card.wait_for()
            text = card.inner_text()
            for words in (NAME, WHY, QUOTE, "From spec of R-1, approved by a person"):
                assert words in text
            assert "Answered" not in text
            assert page.evaluate("document.scrollingElement.scrollWidth") <= viewport["width"]
            if shots := os.environ.get("SHOTS"):
                shoot(page, card, f"{shots}/order-{viewport['width']}.png")
            f.ok(f.c.post(f"{f.p}/approvals/{out['approval_id']}/decide", json={"outcome": "approve"}, headers=UI))
            build(f)
            f.ok(request(f), 201)
            page.reload()
            merge = page.get_by_role("article", name="Merge: Merge task/T-1: Implement add()")
            merge.get_by_text("Changes test files of the project").wait_for()
            text = merge.inner_text()
            for words in ("The project's test command passed on the merged code", "did not run", f"changed {NAME}"):
                assert words in text
            assert "new tests passed" not in text and "does not bring" not in text
            assert page.evaluate("document.scrollingElement.scrollWidth") <= viewport["width"]
            if shots:
                shoot(page, merge, f"{shots}/merge-{viewport['width']}.png")
        finally:
            ctx.close()
