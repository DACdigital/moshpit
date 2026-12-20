"""The Discovery stage line says who acts next, in the words the API gives (next.text).

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import shutil
import socket
import threading
from pathlib import Path

import pytest

from moshpit import db
from moshpit.flow import discovery
from tests.test_ui_mobile import BaseUrl
from tests.ui_demo import DEMO_ID, seed_demo
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
LINE = "[aria-label='Who acts next']"


@pytest.fixture
def app_url(tmp_path):
    """(base_url, set_state): set_state(**fields) changes the Discovery state of the demo project in the database."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    path = tmp_path / "m.db"
    seed_demo(path, tmp_path / "repo")
    app = create_app(path, ui_dist=DIST)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    until(lambda: server.started, "the test server started", observe=lambda: f"started={server.started}")
    conn = db.connect(path)

    def set_state(**fields):
        project = dict(conn.execute("SELECT * FROM project WHERE id = ?", (DEMO_ID,)).fetchone())
        discovery.set_state(conn, project, app.state.bus, **fields)

    base = BaseUrl(f"http://127.0.0.1:{port}")
    base.app = app
    yield base, set_state
    server.should_exit = True
    t.join(timeout=5)
    conn.close()


@pytest.fixture(scope="module")
def browser():
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception:
            chrome = shutil.which("google-chrome") or shutil.which("chromium")
            if not chrome:
                pytest.skip("no browser for playwright")
            try:
                b = p.chromium.launch(executable_path=chrome)
            except Exception as e:
                pytest.skip(f"cannot start a browser: {e}")
        yield b
        b.close()


def test_the_stage_line_shows_the_next_actor_text_of_the_api(browser, app_url):
    base_url, set_state = app_url
    page = browser.new_page()
    try:
        base_url.login(page)  # the API wants the session cookie, as a person's browser has it
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        page.locator(LINE).get_by_text("Waiting for you: tell the analyst what you want to build").wait_for()
        set_state(stage="verdict", ba_ready=True, architect_ready=True, ba_challenged=True, architect_challenged=True,
                  lead_silent=True)
        page.reload()
        page.locator(LINE).get_by_text("Lead did not answer. Waiting for you: Send back or Sign").wait_for()
        set_state(stage="ready", verdict={"best": False, "summary": "s", "tradeoffs": []})
        page.reload()
        page.locator(LINE).get_by_text("Waiting for you: Send back or Sign", exact=True).wait_for()
        assert "sign the brief and the architecture" not in page.locator(LINE).inner_text()
    finally:
        page.close()


@pytest.mark.parametrize("phase, name, route", [("design", "Design", "design"), ("build", "Build", "roadmap")])
def test_a_project_past_discovery_shows_the_signed_state_and_no_buttons_that_would_fail(browser, app_url, tmp_path, phase,
                                                                                         name, route):
    from moshpit.events import EventBus
    from moshpit.gates import approvals

    base_url, _ = app_url
    conn = db.connect(tmp_path / "m.db")
    gate = approvals.raise_gate(conn, EventBus(), DEMO_ID, "phase", "Sign the brief and architecture",
                                payload={"phase_id": "discovery"}).approval
    conn.execute("UPDATE approval SET status = 'approved', decided_by = 'Pat Owner', decider_kind = 'human',"
                 " decided_at = '2026-12-01T10:30:00+00:00' WHERE project_id = ? AND id = ?", (DEMO_ID, gate["id"]))
    conn.execute("UPDATE project SET current_phase = ? WHERE id = ?", (phase, DEMO_ID))
    conn.commit()
    conn.close()
    page = browser.new_page()
    try:
        base_url.login(page)
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        page.locator(LINE).get_by_text("Signed. Discovery is done").wait_for()
        card = page.locator("[aria-label='Signed']")
        card.get_by_text("Signed by Pat Owner").wait_for()
        assert card.locator("time").get_attribute("datetime") == "2026-12-01T10:30:00.000Z"
        assert card.get_by_role("link", name=f"Go to {name}").get_attribute("href").endswith(f"/p/{DEMO_ID}/{route}")
        page.get_by_text(f"the crew works in {name} now").wait_for()
        assert page.get_by_text("the crew works in Design now").count() == (1 if phase == "design" else 0)
        for button in ("Sign it", "Sign anyway", "Send back to fix", "Send"):
            assert page.get_by_role("button", name=button, exact=True).count() == 0, button
    finally:
        page.close()


@pytest.mark.parametrize("order, follows", [(("design", "build"), "Design"), (("build", "design"), "Build")])
def test_the_sign_card_names_the_phase_that_follows_discovery_in_the_template(browser, app_url, tmp_path, order, follows):
    base_url, _ = app_url
    conn = db.connect(tmp_path / "m.db")
    for position, phase in enumerate(order, start=2):  # discovery is first; the template decides what comes next
        conn.execute("UPDATE phase SET position = ? WHERE project_id = ? AND id = ?", (position, DEMO_ID, phase))
    conn.commit()
    conn.close()
    page = browser.new_page()
    try:
        base_url.login(page)
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        page.get_by_text(f"Approving it moves the project to {follows}.").wait_for()
        other = "Build" if follows == "Design" else "Design"
        assert page.get_by_text(f"moves the project to {other}.").count() == 0
    finally:
        page.close()


def test_a_project_past_discovery_without_a_signature_is_closed_and_never_says_signed_by(browser, app_url, tmp_path):
    base_url, _ = app_url
    conn = db.connect(tmp_path / "m.db")
    conn.execute("UPDATE project SET current_phase = 'design' WHERE id = ?", (DEMO_ID,))
    conn.commit()
    conn.close()
    page = browser.new_page()
    try:
        base_url.login(page)
        page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
        page.locator(LINE).get_by_text("without a signature").wait_for()
        assert page.get_by_text("Signed by").count() == 0
        for name in ("Sign it", "Sign anyway", "Send back to fix", "Send"):
            assert page.get_by_role("button", name=name, exact=True).count() == 0, name
    finally:
        page.close()
