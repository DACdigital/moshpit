"""Design review in a real browser while a milestone round is in its design step: the project is in Build. While the
version is an unchanged copy of the accepted one, starting the designer is the next move; after a save, approving is.

Skipped when playwright, a browser or ui/dist is missing."""

import struct
import zlib
from pathlib import Path

import pytest
import yaml

from moshpit import audit, db
from tests.test_ui_mobile import DIST, browser  # noqa: F401  (the browser fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page
from tests.ui_server import serve

SHOTS: Path | None = None  # set by hand to keep pictures of the page


def picture(width: int, height: int) -> bytes:
    """A PNG that looks like a page: a dark bar over a light body."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    rows = b"".join(b"\0" + (bytes((50, 60, 90)) if y < height // 8 else bytes((225, 225, 215))) * width
                    for y in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def screens(repo: Path, version: int) -> None:
    d = repo / ".moshpit" / "design" / f"v{version}"
    d.mkdir(parents=True)
    s = {"id": "home", "title": "Home", "file": "home.html", "png": "home.png", "phone_png": "home.phone.png"}
    (d / "screens.yaml").write_text(yaml.safe_dump({"screens": [s]}))
    (d / "home.html").write_text("<html></html>")
    (d / "home.png").write_bytes(picture(320, 240))
    (d / "home.phone.png").write_bytes(picture(120, 240))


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
    name = "Reports"
    conn.execute("INSERT INTO milestone (project_id, id, name, position, goal, features) VALUES (?, 'M9', ?, 9, 'g',"
                 " '[]')", (DEMO_ID, name))
    conn.execute("INSERT INTO milestone_round (project_id, milestone_id, number, status, seen, screens, created_at,"
                 " updated_at) VALUES (?, 'M9', 1, 'design', '{}', 1, ?, ?)", (DEMO_ID, db.now(), db.now()))
    audit.record(conn, DEMO_ID, "started design version", "design", "v2", {"from": 1, "round": 1},
                 actor_type="moshpit", actor_id="moshpit")
    conn.commit()
    conn.close()
    with serve(create_app(tmp_path / "m.db", ui_dist=DIST)) as base:
        yield base, name


def saved_by_the_designer(tmp_path) -> None:
    conn = db.connect(tmp_path / "m.db")
    audit.record(conn, DEMO_ID, "wrote mockup", "design", "v2/home", {}, actor_type="agent", actor_id="A-05")
    conn.commit()
    conn.close()


@pytest.mark.parametrize("width", [390, 1280])
def test_a_round_says_what_is_next_before_and_after_the_first_change(app, browser, tmp_path, width):  # noqa: F811
    from playwright.sync_api import expect

    base, name = app
    page = browser.new_page(viewport={"width": width, "height": 900})
    posted = []
    try:
        page.route("**/design/start", lambda r: (posted.append(r.request.method), r.fulfill(status=201, json={})))
        page.goto(f"{base}/#/p/{DEMO_ID}/design")
        start = page.get_by_role("button", name="Start the design")
        approve = page.get_by_role("button", name="Approve v2")
        line = page.get_by_text(f"For milestone {name}.")
        expect(line).to_have_text(f"For milestone {name}. v2 is still a copy of v1: start the design to change it.")
        expect(start).to_have_class("btn btn-go")
        expect(approve).to_have_class("btn btn-line")
        expect(page.get_by_role("button", name="Make it clickable")).to_be_enabled()
        expect(page.locator("figure img")).not_to_have_js_property("naturalWidth", 0)  # the copy shows its picture
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        if SHOTS:
            page.screenshot(path=SHOTS / f"8-design-round-copy-{width}.png", full_page=True)
        page.get_by_role("button", name="v1 (accepted)").click()  # no Start button here: the line asks for none
        expect(line).to_have_text(f"For milestone {name}. v2 is still a copy of v1.")
        assert start.count() == 0
        page.get_by_role("button", name="v2", exact=True).click()
        # not "networkidle": it is reached once per page load, so it need not wait for this click's request
        with page.expect_response("**/design/start"):
            start.click()
        assert posted == ["POST"]

        saved_by_the_designer(tmp_path)
        page.reload()
        expect(line).to_have_text(f"For milestone {name}.")
        expect(start).to_have_class("btn btn-line")
        expect(approve).to_have_class("btn btn-go")
        if SHOTS:
            page.screenshot(path=SHOTS / f"8-design-round-changed-{width}.png", full_page=True)
        page.get_by_role("button", name="v1 (accepted)").click()  # an older version is not the designer's
        page.get_by_role("button", name="Approve v1").wait_for()
        assert start.count() == 0
    finally:
        close_page(page)
