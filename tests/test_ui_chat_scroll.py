"""The Discovery chat on a phone: new messages must not move the page under a reader or a typist.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import json
import re
import shutil
import socket
import threading
from pathlib import Path

import pytest

from moshpit import db
from moshpit.events import append_run_event
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import pump
from tests.waiting import WAIT_S, until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
PHONE = {"width": 390, "height": 844}
DESKTOP = {"width": 1280, "height": 800}
LOG = "section[aria-label='Discovery chat'] .log"


@pytest.fixture
def chat(tmp_path):
    """(base_url, say, say_as_human). say(text) adds one analyst message and tells the open page, like a live agent.
    say_as_human(text) stores what the human sent. A real send would start agents, so the tests answer the POST themselves."""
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

    def say_as_human(text):
        append_run_event(conn, app.state.bus, DEMO_ID, "R-chat", "system", {"event": "human_message", "text": text, "to": "both"})

    for i in range(30):  # enough to scroll
        say(f"Earlier message {i}")
    yield f"http://127.0.0.1:{port}", say, say_as_human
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


ROLES = re.compile(rf"/v1/projects/{DEMO_ID}$")  # the request for the roles and agents; the messages are another one
DOC = re.compile(rf"/v1/projects/{DEMO_ID}/discovery$")  # the discovery document that draws the chat; the messages are another one


def open_chat(browser, base_url, roles_answered=None):
    """Open the Discovery chat and wait until it has its final height. The messages draw first; the roles and agents
    (a second request) add a role tag to every row a moment later, which makes the chat taller. The webfonts land
    after the tags on a slow machine: until they do, every row is drawn in a fallback face, and when they land every
    row changes height — a reflow that moves a chat held near the bottom. Wait for the fonts too, like
    open_chat_with_the_messages_first does.

    `roles_answered`, when given, is a list that receives the url of every roles response, so a test can wait for the
    project reload that useAsync schedules on a timer after the mount before it holds the chat."""
    ctx = browser.new_context(viewport=PHONE, is_mobile=True, has_touch=True)
    page = ctx.new_page()
    if roles_answered is not None:
        page.on("response", lambda r: roles_answered.append(r.url) if ROLES.search(r.url) else None)
    page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
    page.get_by_text("Earlier message 29").wait_for()
    page.locator(f"{LOG} .rl").first.wait_for()
    page.evaluate("() => document.fonts.ready")  # no late text reflow may move the chat after the test looks
    next_frames(page)
    return ctx, page


def open_chat_before_the_roles_arrive(browser, base_url):
    """Like open_chat, but the roles request is held back, like on a slow machine: the messages are drawn without role
    tags. Returns (ctx, page, release); release() lets the roles in and waits until their tags are drawn."""
    ctx = browser.new_context(viewport=PHONE, is_mobile=True, has_touch=True)
    page = ctx.new_page()
    held = []
    page.route(ROLES, held.append)
    page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
    page.get_by_text("Earlier message 29").wait_for()
    until(lambda: held, "the roles request was held", observe=lambda: len(held), pump=pump(page))
    assert page.locator(f"{LOG} .rl").count() == 0, "the rows must still be without role tags"

    def release():
        for route in held:
            route.continue_()
        page.unroute(ROLES)  # a later reload must not be held
        page.locator(f"{LOG} .rl").first.wait_for()

    return ctx, page, release


def open_chat_with_the_messages_first(browser, base_url, viewport, mobile):
    """Open the Discovery chat while the discovery document is held back until the messages are in — the order that
    left the chat open above the newest message. The messages are stored while the chat is not drawn yet, so whatever
    follows them finds no element to scroll. Returns (ctx, page) once the chat has its final height."""
    ctx = browser.new_context(viewport=viewport, is_mobile=mobile, has_touch=mobile)
    page = ctx.new_page()
    held = []
    answered = []
    page.route(DOC, held.append)
    page.on("response", lambda r: answered.append(r.url) if r.url.endswith("/discovery/messages") else None)
    page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
    until(lambda: answered, "the messages answered", observe=lambda: len(answered), pump=pump(page))
    until(lambda: held, "the discovery document was held", observe=lambda: len(held), pump=pump(page))
    next_frames(page)  # the messages are in state while the chat is still gated
    for route in held:
        route.continue_()
    page.unroute(DOC)  # a later reload must not be held
    page.get_by_text("Earlier message 29").wait_for()
    page.locator(f"{LOG} .rl").first.wait_for()  # the role tags are the last thing that changes the height
    page.evaluate("() => document.fonts.ready")  # no late text reflow may move the chat after the test looks
    next_frames(page)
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


def next_frames(page):
    """Let the page draw two frames, so a scroll that comes one frame late has happened before the test looks."""
    page.evaluate("() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)))")


def assert_follows_to_the_bottom(page):
    """Wait until the chat is at the new bottom. The limit is a time, like tests/waiting.py."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError  # the browser fixture skips without playwright

    try:
        page.wait_for_function("""(sel) => { const e = document.querySelector(sel); return e.scrollHeight - e.clientHeight - e.scrollTop <= 1 }""",
                               arg=LOG, timeout=WAIT_S * 1000)
    except PlaywrightTimeoutError:
        raise AssertionError(f"the chat should follow to the new bottom; it stayed {gap_to_bottom(page)} px above it") from None


@pytest.mark.parametrize("where, focused, follows", [
    ("top", True, False),     # reading old messages and typing an answer
    ("top", False, False),    # reading old messages
    ("bottom", True, False),  # typing at the bottom: the phone keyboard is up, do not move
    ("bottom", False, True),  # nothing in the way: follow the new message
], ids=["scrolled-up-typing", "scrolled-up", "at-bottom-typing", "at-bottom"])
def test_new_message_moves_the_chat_only_when_the_reader_is_at_the_bottom_and_not_typing(browser, chat, where, focused, follows):
    base_url, say, _ = chat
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
            assert_follows_to_the_bottom(page)
        else:
            next_frames(page)
            assert top(page) == before
    finally:
        ctx.close()


def test_the_chat_stays_at_the_bottom_when_the_roles_arrive_late_and_then_follows_a_new_message(browser, chat):
    base_url, say, _ = chat
    ctx, page, release = open_chat_before_the_roles_arrive(browser, base_url)
    try:
        scroll_to(page, "top")
        scroll_to(page, "bottom")
        release()  # every row gets taller
        assert_follows_to_the_bottom(page)  # the reader was at the bottom and still is
        say("A brand new message")
        page.get_by_text("A brand new message").wait_for(state="attached")
        assert_follows_to_the_bottom(page)
    finally:
        ctx.close()


@pytest.mark.parametrize("focused", [False, True], ids=["scrolled-up", "scrolled-up-typing"])
def test_the_roles_arriving_late_do_not_move_a_reader_who_is_scrolled_up(browser, chat, focused):
    base_url, _, _ = chat
    ctx, page, release = open_chat_before_the_roles_arrive(browser, base_url)
    try:
        scroll_to(page, "top")
        if focused:
            page.get_by_label("Message").focus()
        release()
        next_frames(page)
        assert top(page) == 0
    finally:
        ctx.close()


def answer_sends_as_the_human(page, say_as_human):
    """The send button posts a message that would start agents; store the human message instead and say it was accepted."""
    def handle(route):
        if route.request.method != "POST":
            route.continue_()
            return
        say_as_human(json.loads(route.request.post_data)["text"])
        route.fulfill(status=202, content_type="application/json", body=json.dumps({"started": [], "run_ids": {}}))
    page.route("**/discovery/messages", handle)


def answer_the_post(page, say_as_human, *, store=True, render_first=False, status=202):
    """Answer the send POST like the server would, with the order of events under the test's control.
    store: the server stores the human message (and announces it on the event stream) before it answers.
    render_first: the answer is held back until the page has drawn that message (the stream was faster than the POST).
    status: a refusal such as 500 makes the send fail."""
    def handle(route):
        if route.request.method != "POST":
            route.continue_()
            return
        text = json.loads(route.request.post_data)["text"]
        if store:
            say_as_human(text)
        if render_first:
            page.locator(".msg.me", has_text=text).wait_for(state="attached")
        body = {"started": [], "run_ids": {}} if status == 202 else {"detail": {"code": "SERVER_ERROR", "message": "failed"}}
        route.fulfill(status=status, content_type="application/json", body=json.dumps(body))
    page.route("**/discovery/messages", handle)


def send_from_the_composer(page, text):
    box = page.get_by_label("Message")
    box.fill(text)
    box.press("Control+Enter")


def wait_until_the_send_is_over(page, failed=False):
    if failed:
        page.locator(".errbox").wait_for(state="attached")
    else:
        page.wait_for_function("document.querySelector(\"textarea[aria-label='Message']\").value === ''")


def test_an_agent_message_after_your_send_does_not_move_the_view_when_the_stream_was_faster_than_the_post(browser, chat):
    base_url, say, say_as_human = chat
    ctx, page = open_chat(browser, base_url)
    try:
        answer_the_post(page, say_as_human, render_first=True)  # your message is drawn before the POST returns
        send_from_the_composer(page, "My own question")
        wait_until_the_send_is_over(page)
        scroll_to(page, "top")  # you read up again; the composer keeps focus
        say("The answer of the analyst")
        page.get_by_text("The answer of the analyst").wait_for(state="attached")
        assert top(page) == 0
    finally:
        ctx.close()


def test_a_reload_that_does_not_show_your_message_does_not_use_up_the_jump(browser, chat):
    base_url, say, say_as_human = chat
    ctx, page = open_chat(browser, base_url)
    try:
        answer_the_post(page, say_as_human, store=False)  # the POST is answered, your message is not stored yet
        send_from_the_composer(page, "My own question")
        wait_until_the_send_is_over(page)
        scroll_to(page, "top")
        say("A reload without your message")  # something else is drawn first
        page.get_by_text("A reload without your message").wait_for(state="attached")
        assert top(page) == 0
        say_as_human("My own question")  # now your message arrives
        page.locator(".msg.me", has_text="My own question").wait_for(state="attached")
        assert gap_to_bottom(page) <= 1, "your own message should still jump into view"
    finally:
        ctx.close()


def test_a_failed_send_leaves_no_jump_armed(browser, chat):
    base_url, say, say_as_human = chat
    ctx, page = open_chat(browser, base_url)
    try:
        answer_the_post(page, say_as_human, store=False, status=500)
        send_from_the_composer(page, "My own question")
        wait_until_the_send_is_over(page, failed=True)
        scroll_to(page, "top")
        say_as_human("A message of yours from another window")
        page.locator(".msg.me", has_text="from another window").wait_for(state="attached")
        assert top(page) == 0, "nothing was sent from this page, so nothing may jump"
    finally:
        ctx.close()


def composer_has_focus(page):
    return page.evaluate("document.activeElement && document.activeElement.getAttribute('aria-label') === 'Message'")


@pytest.mark.parametrize("where", ["bottom", "top"], ids=["send-at-bottom", "send-scrolled-up"])
def test_your_own_send_shows_your_message_although_the_composer_keeps_focus(browser, chat, where):
    base_url, _, say_as_human = chat
    ctx, page = open_chat(browser, base_url)
    try:
        answer_sends_as_the_human(page, say_as_human)
        scroll_to(page, "top")
        assert gap_to_bottom(page) > 48, "the test needs a chat that scrolls"
        scroll_to(page, where)
        box = page.get_by_label("Message")
        box.fill("My own question")
        box.press("Control+Enter")  # the keyboard send keeps the focus in the composer, like a phone keyboard
        page.locator(".msg.me", has_text="My own question").wait_for(state="attached")
        assert gap_to_bottom(page) <= 1, "the sent message should be in view"
        assert composer_has_focus(page)
    finally:
        ctx.close()


def test_the_jump_after_your_own_send_happens_once(browser, chat):
    base_url, say, say_as_human = chat
    ctx, page = open_chat(browser, base_url)
    try:
        answer_sends_as_the_human(page, say_as_human)
        box = page.get_by_label("Message")
        box.fill("My own question")
        box.press("Control+Enter")
        page.locator(".msg.me", has_text="My own question").wait_for(state="attached")
        scroll_to(page, "top")  # the human reads up again; the composer still has focus
        assert composer_has_focus(page)
        say("The answer of the analyst")
        page.get_by_text("The answer of the analyst").wait_for(state="attached")
        assert top(page) == 0
    finally:
        ctx.close()


@pytest.mark.parametrize("viewport, mobile", [(PHONE, True), (DESKTOP, False)], ids=["390px", "1280px"])
def test_the_chat_opens_at_the_newest_message_when_the_messages_arrive_before_the_document(browser, chat, viewport, mobile):
    """The document request is held until the messages answer — a forced order, so a few fresh loads are enough."""
    base_url, _, _ = chat
    above = []
    for load in range(3):
        ctx, page = open_chat_with_the_messages_first(browser, base_url, viewport, mobile)
        try:
            gap = gap_to_bottom(page)
            if gap > 1:
                above.append((load, gap))
        finally:
            ctx.close()
    assert not above, f"{len(above)}/3 loads opened above the newest message, first: load {above[0][0]}, {above[0][1]} px up"


def test_a_redraw_without_new_content_does_not_move_the_reader(browser, chat):
    """A redraw that adds no message must leave the reader where they are. Switching the document tab is such a
    redraw: the chat's watched values do not change, but the screen commits. The appearing-log effect runs after
    every commit and must not scroll when the element is the one it already followed."""
    base_url, _, _ = chat
    roles = []
    ctx, page = open_chat(browser, base_url, roles)
    try:
        # useAsync reloads the project once on a timer after the mount (hooks.ts): the reload hands the stick a new
        # detail object, and a reload that commits after the hold re-pins the chat to the bottom. Wait for that reload
        # to have answered — the second roles response — and for its commit, then hold.
        until(lambda: len(roles) >= 2, "the project reloaded once after the mount", observe=lambda: len(roles), pump=pump(page))
        next_frames(page)
        page.evaluate("""(sel) => {
            const el = document.querySelector(sel)
            el.scrollTop = el.scrollHeight - el.clientHeight - 30
        }""", LOG)
        until(lambda: gap_to_bottom(page) == 30, "the chat held 30 px above the bottom",
              observe=lambda: gap_to_bottom(page), pump=pump(page))
        before = top(page)
        page.get_by_role("tab", name="Architecture").click()
        next_frames(page)
        assert top(page) == before
    finally:
        ctx.close()
