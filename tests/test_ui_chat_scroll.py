"""The Discovery chat on a phone: new messages must not move the page under a reader or a typist.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import shutil
import socket
import threading
from pathlib import Path

import pytest

from moshpit import db
from moshpit.events import append_run_event
from tests.ui_demo import DEMO_ID, seed_demo
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
PHONE = {"width": 390, "height": 844}
LOG = "section[aria-label='Discovery chat'] .log"


@pytest.fixture
def chat(tmp_path):
    """chat() -> (base_url, say). say(text) adds one analyst message and tells the open page, like a live agent."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    path = tmp_path / "m.db"
    seed_demo(path, tmp_path / "repo")
    conn = db.connect(path)
    agent = conn.execute("SELECT id FROM agent WHERE project_id = ? AND role_id = 'analyst' LIMIT 1", (DEMO_ID,)).fetchone()["id"]
    now = db.now()
    conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, started_at, created_at) VALUES (?,?,?,?,'plan',?,?)",
                 (DEMO_ID, "R-chat", db.new_uid(), agent, now, now))
    conn.commit()
    app = create_app(path, ui_dist=DIST)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    until(lambda: server.started, "the test server started", observe=lambda: f"started={server.started}")

    def say(text):
        append_run_event(conn, app.state.bus, DEMO_ID, "R-chat", "assistant", {"text": text})

    for i in range(30):  # enough to scroll
        say(f"Earlier message {i}")
    yield f"http://127.0.0.1:{port}", say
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


def open_chat(browser, base_url):
    ctx = browser.new_context(viewport=PHONE, is_mobile=True, has_touch=True)
    page = ctx.new_page()
    page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
    page.get_by_text("Earlier message 29").wait_for()
    return ctx, page


def scroll_to(page, where):
    """Put the chat at the top or the bottom and wait until the page saw the scroll (two frames)."""
    page.evaluate("""async ([sel, where]) => {
        const el = document.querySelector(sel)
        el.scrollTop = where === 'top' ? 0 : el.scrollHeight
        await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)))
    }""", [LOG, where])


def top(page):
    return page.evaluate("(sel) => document.querySelector(sel).scrollTop", LOG)


def gap_to_bottom(page):
    return page.evaluate("(sel) => { const e = document.querySelector(sel); return e.scrollHeight - e.clientHeight - e.scrollTop }", LOG)


@pytest.mark.parametrize("where, focused, follows", [
    ("top", True, False),     # reading old messages and typing an answer
    ("top", False, False),    # reading old messages
    ("bottom", True, False),  # typing at the bottom: the phone keyboard is up, do not move
    ("bottom", False, True),  # nothing in the way: follow the new message
], ids=["scrolled-up-typing", "scrolled-up", "at-bottom-typing", "at-bottom"])
def test_new_message_moves_the_chat_only_when_the_reader_is_at_the_bottom_and_not_typing(browser, chat, where, focused, follows):
    base_url, say = chat
    ctx, page = open_chat(browser, base_url)
    try:
        scroll_to(page, "top")
        assert gap_to_bottom(page) > 48, "the test needs a chat that scrolls"
        scroll_to(page, where)
        if focused:
            page.get_by_label("Message").focus()
        before = top(page)
        say("A brand new message")
        page.get_by_text("A brand new message").wait_for(state="attached")
        if follows:
            assert gap_to_bottom(page) <= 1, "the chat should follow to the new bottom"
        else:
            assert top(page) == before
    finally:
        ctx.close()
