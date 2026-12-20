"""Message and card headers on a phone: the time must not be drawn over the agent's role, whatever the name lengths.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import re
import shutil
import socket
import threading
from pathlib import Path

import pytest

from moshpit import db
from moshpit.events import EventBus, append_run_event
from moshpit.gates import approvals, questions
from tests.test_ui_mobile import BaseUrl
from tests.ui_demo import DEMO_ID, seed_demo
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
LONG_NAME = "Wolfgang Amadeus Mozartsson-Featherstonehaugh"
LONG_LABEL = "SENIOR PRINCIPAL SOLUTIONS ARCHITECT"
LONG_BAND = "The Extraordinarily Long Blueprint Collective"
# (page, header selector, role selector, time selector)
HEADERS = [
    ("discovery", ".msg .who", ".rlb", ".when"),
    ("approvals", ".pass .top2", ".rlb", ".age"),
    ("inbox", ".pass .top2", ".rlb", ".age"),
    ("questions", ".pass .top2", ".rlb", ".age"),
    ("runs", "tbody tr", ".rlb", "time"),                  # the Runs list: agent and role in one cell, "Started" in the last
    ("runs/R-90", "main.content", ".rlb", "dd time"),       # the run view: role under the name, "Started" in the list below
]


@pytest.fixture(scope="module")
def base_url(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("header")
    path = tmp / "m.db"
    seed_demo(path, tmp / "repo")
    conn = db.connect(path)
    conn.execute("UPDATE agent SET stage_name = ? || id WHERE project_id = ?", (LONG_NAME, DEMO_ID))
    conn.execute("UPDATE role SET label = ?, band_name = ? WHERE project_id = ?", (LONG_LABEL, LONG_BAND, DEMO_ID))
    agent = conn.execute("SELECT id FROM agent WHERE project_id = ? AND role_id = 'analyst' LIMIT 1", (DEMO_ID,)).fetchone()["id"]
    now = db.now()
    conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, started_at, created_at) VALUES (?,?,?,?,'plan',?,?)",
                 (DEMO_ID, "R-chat", db.new_uid(), agent, now, now))
    conn.commit()
    append_run_event(conn, None, DEMO_ID, "R-chat", "assistant", {"text": "Hello from the analyst"})
    questions.raise_batch(conn, EventBus(), DEMO_ID,
                          questions.check_batch([{"question": "Which port?", "why": "Firewall.", "suggested_answer": "8080"}]),
                          role="analyst", agent_id=agent, run_id=None, task_id=None)
    approvals.raise_gate(conn, EventBus(), DEMO_ID, "question", "Which payment provider?", agent_id=agent,
                         payload={"question": "Which payment provider?", "role": "analyst"})
    conn.close()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    app = create_app(path, ui_dist=DIST)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    until(lambda: server.started, "the test server started", observe=lambda: f"started={server.started}")
    base = BaseUrl(f"http://127.0.0.1:{port}")
    base.app = app
    yield base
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


# For every header: the role box and the time box must not intersect, and neither may stick out of the header.
BOXES = """([head, role, time]) => [...document.querySelectorAll(head)].map((h) => {
    const r = h.querySelector(role), t = h.querySelector(time)
    if (!r || !t) return null
    // the role box is what is drawn: the tag and the band name, even when the text sticks out of its parent
    const parts = [r, ...r.querySelectorAll('*')].map((e) => e.getBoundingClientRect())
    const a = { left: Math.min(...parts.map((x) => x.left)), right: Math.max(...parts.map((x) => x.right)),
                top: Math.min(...parts.map((x) => x.top)), bottom: Math.max(...parts.map((x) => x.bottom)) }
    const b = t.getBoundingClientRect(), c = h.getBoundingClientRect()
    const hit = a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5
    const out = Math.max(a.right, b.right) > c.right + 0.5
    return { hit, out, role: [a.left, a.top, a.right, a.bottom], time: [b.left, b.top, b.right, b.bottom], head: [c.left, c.right] }
}).filter(Boolean)"""


@pytest.mark.parametrize("width", [360, 400])
@pytest.mark.parametrize("page_name, head, role, time", HEADERS, ids=[h[0] for h in HEADERS])
def test_the_time_never_overlaps_the_role_in_a_header(browser, base_url, page_name, head, role, time, width):
    ctx = browser.new_context(viewport={"width": width, "height": 800}, is_mobile=True, has_touch=True)
    page = ctx.new_page()
    try:
        base_url.login(page)  # the API wants the session cookie, as a person's browser has it
        page.goto(f"{base_url}/#/p/{DEMO_ID}/{page_name}")
        page.locator(head).locator(role).first.wait_for()  # the role shows once the agents are loaded
        page.locator(head).locator(time).first.wait_for()
        boxes = page.evaluate(BOXES, [head, role, time])
        assert boxes, f"no header with a role and a time on {page_name}"
        bad = [b for b in boxes if b["hit"] or b["out"]]
        assert not bad, f"role and time overlap or stick out: {bad[:2]}"
    finally:
        ctx.close()


@pytest.mark.parametrize("width", [360, 400])
def test_the_run_view_with_long_names_does_not_push_the_page_sideways(browser, base_url, width):
    path = "runs/R-90"
    ctx = browser.new_context(viewport={"width": width, "height": 800}, is_mobile=True, has_touch=True)
    page = ctx.new_page()
    try:
        base_url.login(page)
        page.goto(f"{base_url}/#/p/{DEMO_ID}/{path}")
        page.get_by_text(LONG_LABEL.title(), exact=False).first.wait_for()
        assert page.evaluate("document.documentElement.scrollWidth") <= width
    finally:
        ctx.close()


@pytest.mark.parametrize("page_name, where", [("discovery", ".msg .who .when time"), ("approvals", ".pass .top2 .age time"),
                                              ("questions", ".pass .top2 .age time")])
def test_times_show_the_exact_time_and_keep_the_relative_time_as_the_hover_text(browser, base_url, page_name, where):
    ctx = browser.new_context(viewport={"width": 400, "height": 800}, is_mobile=True, has_touch=True)
    page = ctx.new_page()
    try:
        base_url.login(page)
        page.goto(f"{base_url}/#/p/{DEMO_ID}/{page_name}")
        el = page.locator(where).first
        el.wait_for()
        assert re.fullmatch(r"\d{1,2} [A-Z][a-z]{2}( \d{4})? \d{2}:\d{2}", el.inner_text())
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT[\d:.]+Z", el.get_attribute("datetime"))
        assert re.search(r"just now|ago", el.get_attribute("title"))
    finally:
        ctx.close()
