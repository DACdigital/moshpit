"""Design review in a real browser: a saved pin is posted with the screen id, never the screen title.

Skipped when playwright, a browser or ui/dist is missing."""

import socket
import threading

import pytest
import yaml

from moshpit import db
from tests.test_ui_mobile import DIST, BaseUrl, browser  # noqa: F401  (the browser fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.waiting import until

PNG = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c6360f8cfc0f01f0005000201a5f645400000000049454e44ae426082")
TITLE = "Merge gate \u2013 decide"


@pytest.fixture
def app(tmp_path):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    seed_demo(tmp_path / "m.db", tmp_path / "repo")
    d = tmp_path / "repo" / ".moshpit" / "design" / "v1"
    d.mkdir(parents=True)
    screens = [{"id": "gate-merge", "title": TITLE, "file": "gate-merge.html", "png": "gate-merge.png", "phone_png": "gate-merge.phone.png"},
               {"id": "home", "title": "Home", "file": "home.html", "png": "home.png", "phone_png": "home.phone.png"}]
    (d / "screens.yaml").write_text(yaml.safe_dump({"screens": screens}))
    for s in screens:
        (d / s["png"]).write_bytes(PNG)
        (d / s["phone_png"]).write_bytes(PNG)
        (d / s["file"]).write_text("<html></html>")
    conn = db.connect(tmp_path / "m.db")
    conn.execute("INSERT INTO design_version (project_id, version, accepted, created_at) VALUES (?, 1, 0, ?)", (DEMO_ID, db.now()))
    conn.commit()
    conn.close()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    application = create_app(tmp_path / "m.db", ui_dist=DIST)
    server = uvicorn.Server(uvicorn.Config(application, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    until(lambda: server.started, "the test server started", observe=lambda: f"started={server.started}")
    base = BaseUrl(f"http://127.0.0.1:{port}")
    base.app = application
    yield base
    server.should_exit = True
    t.join(timeout=5)


def test_saving_a_pin_posts_the_screen_id_and_the_pin_shows_on_that_screen(app, browser):  # noqa: F811
    page = browser.new_page()
    app.login(page)  # the API wants the session cookie, as a person's browser has it
    posted = []
    page.on("request", lambda r: posted.append(r.post_data_json) if r.method == "POST" and r.url.endswith("/design/comments") else None)
    page.goto(f"{app}/#/p/{DEMO_ID}/design")
    page.get_by_text(TITLE).wait_for()  # the title is the label
    page.locator("figure", has_text=TITLE).locator("img").click()
    page.get_by_placeholder("What should change here?").fill("Make it clearer")
    page.get_by_role("button", name="Pin it").click()
    page.get_by_text("1 open of 1").wait_for()  # saved and listed
    assert [p["screen"] for p in posted] == ["gate-merge"]
    assert page.locator("figure", has_text=TITLE).locator(".pinmark[title='Make it clearer']").count() == 1
    assert page.locator("figure", has_text="Home").locator(".pinmark").count() == 0
    assert "Make it clearer" in page.inner_text("main.content")
    assert page.locator("main.content .card.row .plain", has_text="gate-merge").count() == 1
    page.close()
