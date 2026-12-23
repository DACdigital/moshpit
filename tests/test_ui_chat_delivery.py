"""The Discovery chat marks a message an agent did not take, and lets the human copy it or send it again with one
click. Nothing is sent again by itself.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import json
import shutil
import socket
import threading
from pathlib import Path

import pytest

from moshpit import db
from moshpit.events import append_run_event
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page, pump
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
PHONE = {"width": 390, "height": 844}
SEND = "**/discovery/messages"
TWO_CLICKS = """(b) => { b.click(); b.click() }"""  # inside one task: React has not re-rendered between them


@pytest.fixture
def base_url(tmp_path):
    """The demo project with two chat messages: one the analyst took, one nothing holds (as after a restart)."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    path = tmp_path / "m.db"
    seed_demo(path, tmp_path / "repo")
    conn = db.connect(path)
    conn.execute("UPDATE project SET current_phase = 'discovery' WHERE id = ?", (DEMO_ID,))
    agent = conn.execute("SELECT id FROM agent WHERE project_id = ? AND role_id = 'analyst' LIMIT 1", (DEMO_ID,)).fetchone()["id"]
    now = db.now()
    conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, started_at, created_at) VALUES (?,?,?,?,'plan',?,?)",
                 (DEMO_ID, "R-chat", db.new_uid(), agent, now, now))
    conn.commit()
    for mid, text in (("a", "This one arrived"), ("b", "This one was lost")):
        append_run_event(conn, None, DEMO_ID, "R-chat", "system",
                         {"event": "human_message", "id": mid, "roles": ["analyst"], "to": "analyst", "text": text})
    append_run_event(conn, None, DEMO_ID, "R-chat", "system",
                     {"event": "human_message", "id": "c", "roles": ["analyst"], "text": "attached notes.txt",
                      "attachment": "notes.txt"})
    append_run_event(conn, None, DEMO_ID, "R-chat", "system", {"event": "chat_delivered", "chat": ["a/analyst"]})
    conn.close()
    app = create_app(path, ui_dist=DIST)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    until(lambda: server.started, "the test server started", observe=lambda: f"started={server.started}")
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    t.join(timeout=5)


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


def open_page(browser, base_url, **ctx):
    """The page, and the bodies of the send POSTs it makes. The test answers them: a real send would start agents."""
    context = browser.new_context(viewport=PHONE, **ctx)
    page = context.new_page()
    sent = []

    def answer(route):
        if route.request.method != "POST":
            return route.continue_()
        sent.append(json.loads(route.request.post_data))
        route.fulfill(status=202, json={"started": [], "run_ids": {}})

    page.route(SEND, answer)
    page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
    page.get_by_text("This one was lost").wait_for()
    return page, sent


def test_only_the_lost_message_is_marked_and_one_click_sends_it_once(browser, base_url):
    page, sent = open_page(browser, base_url)
    try:
        lost = page.locator(".msg", has_text="This one was lost")
        assert "Not delivered to the analyst." in lost.inner_text()
        assert "The agent may already have it." in lost.inner_text()
        assert "Not delivered" not in page.locator(".msg", has_text="This one arrived").inner_text()
        page.wait_for_timeout(500)  # a send the page made on its own would be out by now
        assert sent == []  # nothing is sent by itself
        button = lost.get_by_role("button", name="Send again")
        assert button.bounding_box()["height"] >= 44
        button.evaluate(TWO_CLICKS)
        until(lambda: sent, "the resend", pump=pump(page))
        page.wait_for_timeout(500)  # the window for a second POST from the second click
        assert sent == [{"text": "This one was lost", "to": "analyst", "replaces": "R-chat:2"}]
    finally:
        close_page(page)


def test_a_lost_attachment_notice_has_no_buttons_and_a_closed_chat_no_resend(browser, base_url):
    page, _ = open_page(browser, base_url)
    try:
        notice = page.locator(".msg", has_text="attached notes.txt")
        assert "Not delivered to the analyst." in notice.inner_text()
        assert notice.get_by_role("button").count() == 0
        page.route(f"**/v1/projects/{DEMO_ID}/discovery", closed)
        page.reload()
        page.get_by_text("Discovery is closed").wait_for()
        lost = page.locator(".msg", has_text="This one was lost")
        lost.wait_for()  # after the reload the chat is its own request: the banner proves only the discovery one
        assert lost.get_by_role("button", name="Copy text").count() == 1
        assert lost.get_by_role("button", name="Send again").count() == 0
    finally:
        close_page(page)


def closed(route):
    response = route.fetch()
    body = response.json()
    body["next"] = {**body["next"], "actor": "nobody"}
    route.fulfill(response=response, json=body)


def test_a_copy_the_browser_refuses_says_so(browser, base_url):
    page, _ = open_page(browser, base_url)
    try:
        page.evaluate("() => { Object.defineProperty(navigator, 'clipboard', { value: undefined });"
                      " document.execCommand = () => false }")
        page.get_by_role("button", name="Copy text").click()
        page.get_by_text("The browser did not copy the text.").wait_for()
        assert page.get_by_role("button", name="Copied").count() == 0
    finally:
        close_page(page)


@pytest.mark.parametrize("plain_http", [False, True], ids=["clipboard", "no-clipboard-api"])
def test_one_click_copies_the_lost_text(browser, base_url, plain_http):
    page, _ = open_page(browser, base_url, permissions=["clipboard-read", "clipboard-write"])
    try:
        if plain_http:  # what a browser gives a page served over plain HTTP: no navigator.clipboard
            page.evaluate("() => { window.real = navigator.clipboard;"
                          " Object.defineProperty(navigator, 'clipboard', { value: undefined }) }")
        page.get_by_role("button", name="Copy text").click()
        page.get_by_role("button", name="Copied").wait_for()
        assert page.evaluate("() => (window.real || navigator.clipboard).readText()") == "This one was lost"
    finally:
        close_page(page)
