"""The Roadmap page in a real browser: the discovery roadmap shows as a Draft, hostile text stays text, and the
planner roadmap replaces it.

Skipped when playwright, a browser or ui/dist is missing."""

import socket
import threading

import pytest

from moshpit import db
from tests.test_ui_mobile import DIST, BaseUrl, browser  # noqa: F401  (the browser fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.waiting import until

ARCH = ("# Architecture\n\n## First roadmap\n\n### Phase 1\n\n- Login page\n- Cart <script>window.hacked = 1</script>\n\n"
        "[click](javascript:window.hacked=1) <img src=x onerror=\"window.hacked=1\">\n")


@pytest.fixture
def app(tmp_path):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    seed_demo(tmp_path / "m.db", tmp_path / "repo")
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
    yield base, tmp_path
    server.should_exit = True
    t.join(timeout=5)


def open_roadmap(browser, base):  # noqa: F811
    page = browser.new_page()
    base.login(page)  # the API wants the session cookie, as a person's browser has it
    page.goto(f"{base}/#/p/{DEMO_ID}/roadmap")
    page.wait_for_selector("main.content *")
    return page


def test_the_discovery_roadmap_is_a_draft_until_the_planner_roadmap_exists(app, browser):  # noqa: F811
    base, tmp = app
    page = open_roadmap(browser, base)
    page.get_by_text("No roadmap yet").wait_for()  # neither exists: the empty state

    d = tmp / "repo" / ".moshpit" / "discovery"
    d.mkdir(parents=True, exist_ok=True)
    (d / "architecture.md").write_text(ARCH)
    page.reload()
    page.get_by_text("Draft", exact=True).wait_for()
    body = page.inner_text("main.content")
    assert "From discovery. The planner replaces it when the roadmap is written." in body
    assert "Phase 1" in body and "Login page" in body and "No roadmap yet" not in body
    # agent text is text: tags and links are shown as typed, nothing ran, nothing is clickable
    assert "<script>window.hacked = 1</script>" in body and "javascript:window.hacked=1" in body
    assert page.evaluate("window.hacked") is None
    assert page.locator("main.content a[href^='javascript']").count() == 0
    assert page.locator("main.content img, main.content script").count() == 0

    conn = db.connect(tmp / "m.db")
    conn.execute("INSERT INTO milestone (project_id, id, name, position) VALUES (?, 'M0', 'Proof', 0)", (DEMO_ID,))
    conn.commit()
    conn.close()
    page.reload()
    page.get_by_text("Proof").first.wait_for()
    assert page.get_by_text("Draft", exact=True).count() == 0
    assert "Login page" not in page.inner_text("main.content")
    page.close()
