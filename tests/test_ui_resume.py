"""The Resume button on a crew card: it shows only on the card of an agent a restart interrupted (status paused,
step "interrupted by restart") and on no other card, it resumes only that agent's newest interrupted run through the
run resume route when the restart is what interrupted it (its exit_reason "interrupted"): an agent whose newest
interrupted run the user stopped (exit_reason "stopped") shows "This agent has no run to resume" and makes no call, as
does one with nothing interrupted, and a refused resume shows its error on the card. Skipped when playwright, a browser
or ui/dist is missing (CI builds the UI and installs chromium)."""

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
PAUSED = "A-01"  # the agent a restart interrupted; its card is the one the button is about
NO_RUN = "A-06"  # restart-paused too, but with no interrupted run: the message, and no call
RUN_ID = "R-99"  # the paused agent's newest interrupted run, the one the button resumes
FINISHED_RUN = "R-100"  # the same agent's newer, finished run: never resumed (the stop-all shape)
OTHER_RUN = "R-101"  # another agent's interrupted run, newer than R-99: never picked for this agent
STOPPED_AGENT = "A-08"  # restart-paused too, but a lost queued start behind it: its newest interrupted run was stopped
STOPPED_RUN = "R-103"  # the stopped agent's newest interrupted run, exit_reason "stopped": never resumed
NO_RUN_MSG = "This agent has no run to resume"
REFUSED = "run R-99 is still running"  # the error text a 409 from the resume route carries
RESUME_URL = re.compile(rf"/v1/projects/{DEMO_ID}/runs/[^/]+/resume$")

# (status, step) per agent, with the steps the run manager writes: the three restart pauses, the pauses and states
# where Resume must not show (a rate limit, a blocking PO question, an auth failure, a stopped agent, a running
# one), and every other agent idle.
AGENT_STATES = {
    PAUSED: ("paused", "interrupted by restart"),
    "A-02": ("paused", "rate limit"),
    "A-03": ("paused", "waiting for the PO: which checkout flow?"),
    "A-04": ("paused", "auth failed: no credentials for the seat. Fix integrations.yaml and start again."),
    "A-05": ("stopped", None),
    NO_RUN: ("paused", "interrupted by restart"),
    STOPPED_AGENT: ("paused", "interrupted by restart"),
    "A-07": ("running", None),
}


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
    """The demo crew in the states a restart leaves behind and the ones it must not touch: yields (base_url).

    The agents and runs are set by hand after the server started, because at start the run manager puts every agent
    that was running back and ends its leftover runs: no run of a previous process is alive."""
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
    conn = db.connect(path)
    try:
        ids = [r["id"] for r in conn.execute("SELECT id FROM agent WHERE project_id = ?", (DEMO_ID,))]
        for aid in ids:
            status, step = AGENT_STATES.get(aid, ("done", None))
            started = db.now() if step == "interrupted by restart" else None
            conn.execute("UPDATE agent SET status = ?, step = ?, started_at = ? WHERE project_id = ? AND id = ?",
                         (status, step, started, DEMO_ID, aid))
        # The runs carry the exit reasons the manager really writes: recovery ends a leftover run as interrupted with
        # exit_reason "interrupted" ("interrupted by restart" is only the agent's step), a stop ends one with
        # exit_reason "stopped". R-99: the paused agent's interrupted run. R-100: the same agent's newer, finished
        # run — the stop-all shape, where a dropped queued start leaves a finished run newest — which must never be
        # resumed. R-101: another agent's interrupted run, newer than R-99, which must never be picked for this
        # agent. R-103: the stopped agent's newest interrupted run, one the user stopped, behind the pause a lost
        # queued start leaves. Inserted in this order so the later runs are newer (the list orders by started_at,
        # then rowid, newest first).
        for rid, agent, status, session, exit_reason in ((RUN_ID, PAUSED, "interrupted", "sess-demo", "interrupted"),
                                                         (FINISHED_RUN, PAUSED, "finished", None, None),
                                                         (OTHER_RUN, "A-05", "interrupted", "sess-other", "interrupted"),
                                                         (STOPPED_RUN, STOPPED_AGENT, "interrupted", "sess-stopped", "stopped")):
            conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, session_id, exit_reason,"
                         " started_at, ended_at, created_at) VALUES (?,?,?,?,'build',?,?,?,?,?,?)",
                         (DEMO_ID, rid, db.new_uid(), agent, status, session, exit_reason,
                          db.now(), db.now(), db.now()))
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


def test_only_the_restart_paused_cards_have_a_resume_button(browser, crew_url):
    base_url = crew_url
    page = open_crew(browser, base_url)
    try:
        assert page.locator(CARDS).count() > 3  # the crew is bigger than the three restart-paused agents
        # the button is on the three cards a restart paused, and nowhere else on the page
        assert page.get_by_role("button", name="Resume").count() == 3
        for aid in (PAUSED, NO_RUN, STOPPED_AGENT):
            assert card_of(page, aid).get_by_role("button", name="Resume").count() == 1
    finally:
        page.close()


@pytest.mark.parametrize("agent_id", ["A-02", "A-03", "A-04", "A-05", "A-07"],
                         ids=["rate-limit", "waiting-for-PO", "auth-failure", "stopped", "running"])
def test_a_card_that_is_not_a_restart_pause_has_no_resume_button(browser, crew_url, agent_id):
    base_url = crew_url
    page = open_crew(browser, base_url)
    try:
        card = card_of(page, agent_id)
        assert card.count() == 1  # the agent's own card
        assert card.get_by_role("button", name="Resume").count() == 0
    finally:
        page.close()


def test_resume_picks_the_newest_interrupted_run_not_the_newer_finished_one(browser, crew_url):
    base_url = crew_url
    page = open_crew(browser, base_url)

    def on_resume(route):
        route.fulfill(status=201, headers={"content-type": "application/json"},
                      body='{"id": "R-102", "agent_id": "A-01", "status": "running"}')

    page.route(RESUME_URL, on_resume)
    try:
        card = card_of(page, PAUSED)
        # A routed request only reaches its handler while playwright waits on the page, so the resume is awaited
        # here; polling a plain list would never let the handler run.
        with page.expect_response(RESUME_URL) as done:
            card.get_by_role("button", name="Resume").click()
        assert done.value.request.method == "POST"
        # the agent's newest run R-100 is finished (the stop-all shape): it is not resumed, the interrupted R-99 is
        assert done.value.request.url == f"{base_url}/v1/projects/{DEMO_ID}/runs/{RUN_ID}/resume"
        assert done.value.status == 201
        # the card comes back usable: no error, the button can be clicked again
        button = card.get_by_role("button", name="Resume")
        until(lambda: button.is_enabled() and REFUSED not in card.inner_text(),
              "the card usable after the resume", observe=card.inner_text)
    finally:
        close_page(page)


def test_another_agents_newer_run_is_never_picked(browser, crew_url):
    base_url = crew_url
    page = open_crew(browser, base_url)

    def on_resume(route):
        route.fulfill(status=201, headers={"content-type": "application/json"},
                      body='{"id": "R-102", "agent_id": "A-01", "status": "running"}')

    page.route(RESUME_URL, on_resume)
    try:
        card = card_of(page, PAUSED)
        # R-101 is another agent's interrupted run and the newest of all: the paused agent's R-99 is still the one
        # posted, so a run of another agent is never resumed from this card
        with page.expect_response(RESUME_URL) as done:
            card.get_by_role("button", name="Resume").click()
        assert done.value.request.url == f"{base_url}/v1/projects/{DEMO_ID}/runs/{RUN_ID}/resume"
    finally:
        close_page(page)


def test_an_agent_with_no_interrupted_run_shows_the_message_and_makes_no_call(browser, crew_url):
    base_url = crew_url
    page = open_crew(browser, base_url)
    posted = []

    def on_resume(route):
        posted.append(route.request.url)
        route.fulfill(status=201, headers={"content-type": "application/json"},
                      body='{"id": "R-102", "agent_id": "A-06", "status": "running"}')

    page.route(RESUME_URL, on_resume)
    try:
        card = card_of(page, NO_RUN)
        card.get_by_role("button", name="Resume").click()
        until(lambda: NO_RUN_MSG in card.inner_text(), "the no-run message on the card", observe=card.inner_text)
        # the error is only shown once the click ran to its end: no resume was posted for an agent with no
        # interrupted run, not another agent's newest one
        assert posted == []
    finally:
        close_page(page)


def test_an_agent_whose_newest_interrupted_run_was_stopped_shows_the_message_and_makes_no_call(browser, crew_url):
    base_url = crew_url
    page = open_crew(browser, base_url)
    posted = []

    def on_resume(route):
        posted.append(route.request.url)
        route.fulfill(status=201, headers={"content-type": "application/json"},
                      body='{"id": "R-102", "agent_id": "A-08", "status": "running"}')

    page.route(RESUME_URL, on_resume)
    try:
        card = card_of(page, STOPPED_AGENT)
        card.get_by_role("button", name="Resume").click()
        until(lambda: NO_RUN_MSG in card.inner_text(), "the no-run message on the card", observe=card.inner_text)
        # a restart that lost a queued start pauses an agent whose newest interrupted run the user stopped: the
        # stopped run is not resumed, so no call is posted
        assert posted == []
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