"""The home page says why nothing starts while a push key cannot be told, and stops saying it once it can.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

from pathlib import Path

import pytest

from moshpit.integrations import config
from tests.test_ui_mobile import browser  # noqa: F401 (fixture)
from tests.ui_demo import seed_demo
from tests.ui_server import serve

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"


@pytest.mark.parametrize("width", [390, 1440], ids=["phone", "desktop"])
def test_the_home_page_says_which_push_key_stops_the_starts(tmp_path, browser, width):  # noqa: F811
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    path = tmp_path / "m.db"
    seed_demo(path, tmp_path / "repo")
    app = create_app(path, ui_dist=DIST)
    settings = app.state.runs.data_dir / config.FILE
    settings.write_text("other: {push: {key: 17}}\n")
    with serve(app, join_timeout=10) as base:
        page = browser.new_page(viewport={"width": width, "height": 844})
        try:
            page.goto(f"{base}/#/")
            alert = page.get_by_role("alert").filter(has_text="push.key")
            alert.wait_for()
            assert alert.inner_text().strip() == (
                "integrations.yaml: other.push.key must be the path of a file. "
                "No project starts runs or commands until this entry is corrected or removed.")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            settings.write_text("other: {push: {}}\n")
            page.reload()
            page.get_by_role("heading", name="All projects").wait_for()
            page.get_by_role("article").first.wait_for()
            assert page.get_by_role("alert").count() == 0
        finally:
            page.close()
