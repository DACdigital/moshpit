"""The Open questions screen in a real browser: a batch of agent questions, answered one at a time.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import shutil
import socket
import threading
from pathlib import Path

import pytest

from moshpit import db
from moshpit.events import EventBus
from moshpit.gates import approvals, questions
from tests.ui_demo import DEMO_ID, seed_demo
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
BATCH = [
    {"question": "Which database should we use?", "why": "It decides the schema.", "suggested_answer": "SQLite",
     "options": ["SQLite", "Postgres"]},
    {"question": "Which port does it listen on?", "why": "Firewall rules need it.", "suggested_answer": "8080"},
    {"question": "What is the product called?", "why": "It goes in the title bar.", "suggested_answer": "Moshpit"},
]


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("questions")
    path = tmp / "m.db"
    seed_demo(path, tmp / "repo")
    conn = db.connect(path)
    conn.execute("UPDATE approval SET status = 'withdrawn' WHERE status = 'open'")  # leave only our questions
    conn.commit()
    questions.raise_batch(conn, EventBus(), DEMO_ID, questions.check_batch(BATCH), role="backend-dev", agent_id="A-05",
                          run_id=None, task_id=None)
    conn.close()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(path, ui_dist=DIST), host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    until(lambda: server.started, "the test server started", observe=lambda: f"started={server.started}")
    yield f"http://127.0.0.1:{port}", path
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


def test_three_questions_are_answered_one_at_a_time_and_leave_the_list(browser, env):
    base_url, path = env
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    try:
        # Your move names the questions and points to the list
        page.goto(f"{base_url}/#/p/{DEMO_ID}")
        page.get_by_text("Answer 3 backend-dev questions").wait_for()
        page.get_by_role("button", name="Answer").first.click()
        page.get_by_role("heading", name="Open questions").wait_for()

        # numbered, with who asks, why and the suggestion
        cards = page.locator("article.pass")
        assert cards.count() == 3
        assert [c.get_attribute("aria-label").split(":")[0] for c in cards.all()] == ["Q-1", "Q-2", "Q-3"]
        first = cards.nth(0)
        assert "Which database should we use?" in first.inner_text()
        assert "Why it matters: It decides the schema." in first.inner_text()
        assert "Suggested answer: SQLite" in first.inner_text()
        assert "A-05" in first.inner_text() or "backend" in first.inner_text().lower()

        # an answer box per question, empty at first; "Use suggested" fills it
        boxes = page.get_by_role("textbox")
        assert boxes.count() == 3 and all(boxes.nth(i).input_value() == "" for i in range(3))
        second = cards.nth(1)
        second.get_by_role("button", name="Use suggested").click()
        assert second.get_by_role("textbox").input_value() == "8080"
        second.get_by_role("button", name="Answer").click()

        # the answered question drops off; the other two stay
        page.get_by_text("Which port does it listen on?").wait_for(state="detached")
        assert cards.count() == 2
        assert [c.get_attribute("aria-label").split(":")[0] for c in cards.all()] == ["Q-1", "Q-3"]

        # Your move counts the two that are left
        page.goto(f"{base_url}/#/p/{DEMO_ID}")
        page.get_by_text("Answer 2 backend-dev questions").wait_for()
    finally:
        page.close()

    conn = db.connect(path)
    try:
        done = [a for a in approvals.list_approvals(conn, DEMO_ID, "answered") if a["gate"] == "stuck"]
    finally:
        conn.close()
    assert [(a["payload"]["number"], a["answer"]) for a in done] == [(2, "8080")]  # the agent gets this answer as a message
