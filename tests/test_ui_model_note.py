"""The project page says which local model endpoint has a wrong setting.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

from pathlib import Path

import pytest

from tests.test_local_model import BOX, write_cfg
from tests.test_ui_mobile import browser  # noqa: F401 (fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_server import serve

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"


@pytest.mark.parametrize("width", [390, 1440], ids=["phone", "desktop"])
def test_the_project_page_names_the_endpoint_with_the_wrong_setting(tmp_path, browser, width):  # noqa: F811
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    path = tmp_path / "m.db"
    seed_demo(path, tmp_path / "repo")
    app = create_app(path, ui_dist=DIST)
    write_cfg(app.state.runs.data_dir, {"box": {**BOX, "context": "64k"}, "good": BOX}, pid=DEMO_ID)
    with serve(app, join_timeout=10) as base:
        page = browser.new_page(viewport={"width": width, "height": 844})
        try:
            page.goto(f"{base}/#/p/{DEMO_ID}")
            note = page.get_by_role("note").filter(has_text="whole number")
            note.wait_for()
            assert note.inner_text().strip() == (
                "Endpoint 'box': context must be a whole number above 0. Fix integrations.yaml; other endpoints work.")
        finally:
            page.close()
