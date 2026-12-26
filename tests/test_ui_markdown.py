"""Code fences in an agent's Discovery message: the text between two ``` lines is one <pre> block kept exactly as
written (the language name after the opening fence is not shown), an unclosed fence runs to the end of the text, a
long line scrolls inside the block and not the page, the text around a block is shown as before, and no HTML from
the text is ever put into the page.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

from pathlib import Path

import pytest

from moshpit import db
from moshpit.events import append_run_event
from tests.test_ui_mobile import browser  # noqa: F401  (the browser fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_server import serve

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
PHONE = {"width": 390, "height": 844}
DESKTOP = {"width": 1280, "height": 900}
LOG = "section[aria-label='Discovery chat'] .log"

CODE = 'def greet(name):\n    return "hello " + name\n\n*star* #hash -dash <b>raw</b>'
MSG_FENCE = f"Before the block.\n\n```python\n{CODE}\n```\n\nAfter the block."
MSG_UNCLOSED = "Start.\n\n```\nfirst line\nsecond line"
MSG_LONG = "Here:\n\n```\n" + "L" * 400 + "\n```\nDone."
MSG_AROUND = "Before.\n\n```\ncode here\n```\n\nAfter.\n\n- one item\n- two items"
MSG_HTML = ("<img src=x onerror=alert(1)> plain.\n\n```\n<img src=x onerror=alert(2)>\n<script>alert(3)</script>\n"
            "```\n<img src=x onerror=alert(4)>")


@pytest.fixture
def chat(tmp_path):
    """(base_url, say): the demo project with a run for the analyst; say(text) stores one message the agent said."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    path, repo = tmp_path / "m.db", tmp_path / "repo"
    seed_demo(path, repo)
    conn = db.connect(path)
    agent = conn.execute("SELECT id FROM agent WHERE project_id = ? AND role_id = 'analyst' LIMIT 1",
                         (DEMO_ID,)).fetchone()["id"]
    now = db.now()
    conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, started_at, created_at)"
                 " VALUES (?,?,?,?,'plan',?,?)", (DEMO_ID, "R-chat", db.new_uid(), agent, now, now))
    conn.commit()
    app = create_app(path, ui_dist=DIST)
    with serve(app) as base:
        def say(text):
            append_run_event(conn, app.state.bus, DEMO_ID, "R-chat", "assistant", {"text": text})

        yield base, say
    conn.close()


def open_chat(browser, base_url, say, text, marker, viewport):
    """Store one agent message and open the Discovery chat on it. The bubble holding the marker is the message."""
    say(text)
    page = browser.new_page(viewport=viewport)
    dialogs = []
    page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
    page.goto(f"{base_url}/#/p/{DEMO_ID}/discovery")
    bub = page.locator(".msg .bub", has_text=marker)
    bub.wait_for()
    page.evaluate("() => document.fonts.ready")  # the width of a long line depends on the face it lands in
    return page, bub, dialogs


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_a_text_between_two_fences_is_one_pre_kept_as_written(chat, browser, viewport):
    from playwright.sync_api import expect

    base_url, say = chat
    page, bub, dialogs = open_chat(browser, base_url, say, MSG_FENCE, "Before the block.", viewport)
    try:
        pre = bub.locator("pre")
        expect(pre).to_have_count(1)
        assert pre.text_content() == CODE  # line breaks, spaces, * # - and < stay as written
        assert "python" not in bub.text_content()  # the language name is not shown as text
        assert "```" not in bub.text_content()  # the fence lines are not shown either
        assert pre.locator("b").count() == 0  # <b>raw</b> stays plain text
        assert not dialogs
    finally:
        page.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_b_an_unclosed_fence_runs_to_the_end_of_the_text(chat, browser, viewport):
    from playwright.sync_api import expect

    base_url, say = chat
    page, bub, dialogs = open_chat(browser, base_url, say, MSG_UNCLOSED, "Start.", viewport)
    try:
        pre = bub.locator("pre")
        expect(pre).to_have_count(1)
        assert pre.text_content() == "first line\nsecond line"
        assert bub.text_content().endswith("second line")  # nothing is dropped or shown after the block
        assert not dialogs
    finally:
        page.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_c_a_long_line_scrolls_inside_the_block_and_not_the_page(chat, browser, viewport):
    from playwright.sync_api import expect

    base_url, say = chat
    page, bub, dialogs = open_chat(browser, base_url, say, MSG_LONG, "Here:", viewport)
    try:
        pre = bub.locator("pre")
        expect(pre).to_have_count(1)
        assert pre.evaluate("el => el.scrollWidth > el.clientWidth")  # the block itself scrolls
        assert pre.evaluate("el => getComputedStyle(el).overflowX") in ("auto", "scroll")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")  # the page does not
        log = page.locator(LOG)
        assert log.evaluate("el => el.scrollWidth <= el.clientWidth")  # nor does the chat panel
        assert not dialogs
    finally:
        page.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_d_text_before_and_after_a_block_is_shown_as_today(chat, browser, viewport):
    from playwright.sync_api import expect

    base_url, say = chat
    page, bub, dialogs = open_chat(browser, base_url, say, MSG_AROUND, "Before.", viewport)
    try:
        kids = bub.locator(".md > *")
        expect(kids).to_have_count(4)
        assert kids.evaluate_all("els => els.map(e => e.tagName)") == ["P", "PRE", "P", "UL"]
        assert kids.nth(0).text_content() == "Before."
        assert kids.nth(1).text_content() == "code here"
        assert kids.nth(2).text_content() == "After."
        assert kids.nth(3).locator("li").all_text_contents() == ["one item", "two items"]
        assert not dialogs
    finally:
        page.close()


@pytest.mark.parametrize("viewport", [PHONE, DESKTOP], ids=["phone", "desktop"])
def test_e_no_html_from_the_text_is_ever_put_into_the_page(chat, browser, viewport):
    from playwright.sync_api import expect

    base_url, say = chat
    page, bub, dialogs = open_chat(browser, base_url, say, MSG_HTML, "plain.", viewport)
    try:
        expect(bub.locator("img")).to_have_count(0)  # an injected <img> would fail to load and alert
        assert bub.locator("script").count() == 0
        assert not dialogs  # no onerror ever ran
        text = bub.text_content()
        assert "<img src=x onerror=alert(1)> plain." in text  # outside the block: plain text
        pre = bub.locator("pre")
        expect(pre).to_have_count(1)
        assert pre.text_content() == "<img src=x onerror=alert(2)>\n<script>alert(3)</script>"  # inside: plain text
        assert "<img src=x onerror=alert(4)>" in text  # after the block: plain text
    finally:
        page.close()


# message -> the blocks it is shown as, (tag, words that must be readable in it). No line may get lost.
FENCE_ROWS = {
    "text-on-the-fence-line": ("Run these:\n```npm test``` runs them.\nThen push.",
                               [("P", ["Run these:", "npm test", "runs them.", "Then push."])]),
    "text-after-a-closing-fence": ("Top.\n```\ncode\n``` done, now read this\nmore",
                                   [("P", ["Top."]), ("PRE", ["code", "``` done, now read this", "more"])]),
    "four-backticks": ("````\n```\ninner\n```\n````\nAfter.",
                       [("PRE", ["```\ninner\n```"]), ("P", ["After."])]),
    "fence-after-a-list-marker": ("Top.\n- ```\n  code\n  ```\nAfter.",
                                  [("P", ["Top."]), ("UL", []), ("PRE", ["code"]), ("P", ["After."])]),
    "a-sentence-on-the-opening-fence": ("Top.\n``` run this first\nls\n```",
                                        [("P", ["Top."]), ("PRE", ["run this first", "ls"])]),
}


@pytest.mark.parametrize("name", FENCE_ROWS)
def test_f_no_line_of_a_message_gets_lost_at_a_fence(chat, browser, name):
    from playwright.sync_api import expect

    base_url, say = chat
    text, want = FENCE_ROWS[name]
    page, bub, dialogs = open_chat(browser, base_url, say, text, want[-1][1][-1].split("\n")[0], DESKTOP)
    try:
        kids = bub.locator(".md > *")
        expect(kids).to_have_count(len(want))
        assert kids.evaluate_all("els => els.map(e => e.tagName)") == [tag for tag, _ in want]
        for n, (_, words) in enumerate(want):
            for word in words:
                assert word in kids.nth(n).text_content(), f"{word!r} is not in block {n}"
    finally:
        page.close()
