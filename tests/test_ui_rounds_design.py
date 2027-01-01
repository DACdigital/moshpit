"""Design review in a real browser while a milestone round is in its design step: the project is in Build, and the page
offers to start the designer on the copy of the accepted screens.

Skipped when playwright, a browser or ui/dist is missing."""

from pathlib import Path

import pytest
import yaml

from moshpit import audit, db
from tests.test_ui_design_pin import PNG
from tests.test_ui_mobile import DIST, browser  # noqa: F401  (the browser fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page
from tests.ui_server import serve

SHOTS: Path | None = None  # set by hand to keep pictures of the page


def screens(repo: Path, version: int) -> None:
    d = repo / ".moshpit" / "design" / f"v{version}"
    d.mkdir(parents=True)
    s = {"id": "home", "title": "Home", "file": "home.html", "png": "home.png", "phone_png": "home.phone.png"}
    (d / "screens.yaml").write_text(yaml.safe_dump({"screens": [s]}))
    (d / "home.html").write_text("<html></html>")
    (d / "home.png").write_bytes(PNG)
    (d / "home.phone.png").write_bytes(PNG)


@pytest.fixture
def app(tmp_path):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    seed_demo(tmp_path / "m.db", tmp_path / "repo")
    screens(tmp_path / "repo", 1)
    screens(tmp_path / "repo", 2)
    conn = db.connect(tmp_path / "m.db")
    for version, accepted in ((1, 1), (2, 0)):
        conn.execute("INSERT INTO design_version (project_id, version, accepted, created_at) VALUES (?,?,?,?)",
                     (DEMO_ID, version, accepted, db.now()))
    conn.execute("UPDATE project SET current_phase = 'build' WHERE id = ?", (DEMO_ID,))
    conn.execute("INSERT INTO milestone_round (project_id, milestone_id, number, status, seen, screens, created_at,"
                 " updated_at) VALUES (?, 'M9', 1, 'design', '{}', 1, ?, ?)", (DEMO_ID, db.now(), db.now()))
    audit.record(conn, DEMO_ID, "started design version", "design", "v2", {"from": 1, "round": 1},
                 actor_type="moshpit", actor_id="moshpit")
    conn.commit()
    conn.close()
    with serve(create_app(tmp_path / "m.db", ui_dist=DIST)) as base:
        yield base


@pytest.mark.parametrize("width", [390, 1280])
def test_a_round_offers_to_start_the_designer_on_the_copy(app, browser, width):  # noqa: F811
    page = browser.new_page(viewport={"width": width, "height": 900})
    posted = []
    try:
        page.route("**/design/start", lambda r: (posted.append(r.request.method), r.fulfill(status=201, json={})))
        page.goto(f"{app}/#/p/{DEMO_ID}/design")
        start = page.get_by_role("button", name="Start the design")
        start.wait_for()
        assert page.get_by_role("button", name="Approve v2").is_enabled()
        assert page.get_by_role("button", name="Make it clickable").is_enabled()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        if SHOTS:
            page.screenshot(path=SHOTS / f"8-design-round-{width}.png", full_page=True)
        start.click()
        page.wait_for_load_state("networkidle")
        assert posted == ["POST"]
        page.get_by_role("button", name="v1 (accepted)").click()  # an older version is not the designer's
        page.get_by_role("button", name="Approve v1").wait_for()
        assert start.count() == 0
    finally:
        close_page(page)
