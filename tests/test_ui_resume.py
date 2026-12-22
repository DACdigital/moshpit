"""The Resume button on a paused crew card: it shows on the card of the agent a restart interrupted and on no other
card, it resumes that agent's newest run through the run resume route, and a refused resume shows its error on the
card. Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import re
import shutil
import socket
import threading
from pathlib import Path

import pytest

from moshpit import db
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
PHONE = {"width": 390, "height": 844}
DESKTOP = {"width": 1440, "height": 900}
CREW = f"/p/{DEMO_ID}/crew"
CARDS = ".crewgrid .card"
PAUSED = "A-01"  # the agent the restart interrupted; A-05 has an interrupted run too but stays idle
RUN_ID = "R-99"  # the paused agent's newest run, the one the button resumes
REFUSED = "run R-99 is still running"  # the error text a 409 from the resume route carries
RESUME_URL = re.compile(rf"/v1/projects/{DEMO_ID}/runs/[^/]+/resume$")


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


@pytest.fixture
def crew_url(tmp_path):
    """The demo crew with one paused agent: the state a restart leaves behind. Yields (base_url).

    The paused agent and its interrupted run are written after the server started, because at start the run manager
    puts every agent that was running back and ends its leftover runs: no run of a previous process is alive."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    path = tmp_path / "m.db"
    seed_demo(path, tmp_path / "repo")
    # A task left in building or review is work the server takes up again at boot and starts a run for; here they
    # are all done, so the server leaves the crew alone.
    conn = db.connect(path)
    try:
        conn.execute("UPDATE task SET status = 'done' WHERE project_id = ?", (DEMO_ID,))
        conn.commit()
    finally:
        conn.close()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(path, ui_dist=DIST), host="127.0.0.1", port=port,
                                           log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    until(lambda: server.started, "the test server started", observe=lambda: f"started={server.started}")
    # Every agent is set by hand after the server started: the seeded runs R-90 and R-91 were 'running', so the
    # start's recover() paused their agents (A-01 and A-05) and left two paused cards. Here every agent is idle
    # again except the one this test is about, which is the paused agent a restart interrupts.
    conn = db.connect(path)
    try:
        ids = [r["id"] for r in conn.execute("SELECT id FROM agent WHERE project_id = ?", (DEMO_ID,))]
        for aid in ids:
            status, step, started = ("paused", "interrupted by restart", db.now()) if aid == PAUSED else ("done", None, None)
            conn.execute("UPDATE agent SET status = ?, step = ?, started_at = ? WHERE project_id = ? AND id = ?",
                         (status, step, started, DEMO_ID, aid))
        conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, session_id, exit_reason,"
                     " started_at, ended_at, created_at) VALUES (?,?,?,?,'build','interrupted',?,"
                     " 'interrupted by restart',?,?,?)",
                     (DEMO_ID, RUN_ID, db.new_uid(), PAUSED, "sess-demo", db.now(), db.now(), db.now()))
        conn.commit()
    finally:
        conn.close()
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    t.join(timeout=5)


def open_crew(browser, base_url, viewport=DESKTOP):
    page = browser.new_page(viewport=viewport)
    page.goto(f"{base_url}/#{CREW}")
    page.locator(CARDS).first.wait_for()
    return page


def card_of(page, agent_id):
    """The card that shows the agent id."""
    return page.locator(CARDS, has_text=agent_id)


def test_only_the_paused_card_has_a_resume_button(browser, crew_url):
    base_url = crew_url
    page = open_crew(browser, base_url)
    try:
        assert page.locator(CARDS).count() > 1  # a crew of more than the paused agent
        assert page.get_by_role("button", name="Resume").count() == 1
        assert card_of(page, PAUSED).get_by_role("button", name="Resume").count() == 1
        # an agent whose run was interrupted too but that is idle now: no button on its card
        assert card_of(page, "A-05").get_by_role("button", name="Resume").count() == 0
    finally:
        page.close()


def test_resume_sends_the_newest_run_of_the_agent(browser, crew_url):
    base_url = crew_url
    page = open_crew(browser, base_url)

    def on_resume(route):
        route.fulfill(status=201, headers={"content-type": "application/json"},
                      body='{"id": "R-100", "agent_id": "A-01", "status": "running"}')

    page.route(RESUME_URL, on_resume)
    try:
        card = card_of(page, PAUSED)
        # A routed request only reaches its handler while playwright waits on the page, so the resume is awaited
        # here; polling a plain list would never let the handler run.
        with page.expect_response(RESUME_URL) as done:
            card.get_by_role("button", name="Resume").click()
        assert done.value.request.method == "POST"
        assert done.value.request.url == f"{base_url}/v1/projects/{DEMO_ID}/runs/{RUN_ID}/resume"
        assert done.value.status == 201
        # the card comes back usable: no error, the button can be clicked again
        button = card.get_by_role("button", name="Resume")
        until(lambda: button.is_enabled() and REFUSED not in card.inner_text(),
              "the card usable after the resume", observe=card.inner_text)
    finally:
        close_page(page)


def test_a_refused_resume_shows_its_error_on_the_card(browser, crew_url):
    base_url = crew_url
    page = open_crew(browser, base_url)

    def refuse(route):
        route.fulfill(status=409, headers={"content-type": "application/json"},
                      body=f'{{"error": {{"code": "RUN_ACTIVE", "message": "{REFUSED}", "details": []}}}}')

    page.route(RESUME_URL, refuse)
    try:
        card = card_of(page, PAUSED)
        card.get_by_role("button", name="Resume").click()
        until(lambda: REFUSED in card.inner_text(), "the error of the refused resume on the card",
              observe=card.inner_text)
        # the button stays on the card, so the resume can be tried again
        assert card.get_by_role("button", name="Resume").is_enabled()
    finally:
        close_page(page)


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_the_resume_button_is_usable_at_phone_and_desktop_width(browser, crew_url, viewport):
    base_url = crew_url
    page = open_crew(browser, base_url, viewport)
    try:
        w = page.evaluate("[document.scrollingElement.scrollWidth, innerWidth]")
        assert w[0] <= w[1], f"the crew page scrolls sideways: {w[0]} > {w[1]}"
        button = card_of(page, PAUSED).get_by_role("button", name="Resume")
        button.wait_for()
        assert button.is_visible()
        if viewport["width"] < 500:  # a thumb has to reach it
            box = button.bounding_box()
            assert box["height"] >= 44 and box["width"] >= 44, box
    finally:
        page.close()