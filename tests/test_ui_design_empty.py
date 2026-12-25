"""Design review in a real browser: a version without screens cannot be approved and can be started again.

Skipped when playwright, a browser or ui/dist is missing."""

import socket
import threading

import pytest

from moshpit import db
from moshpit.runs.manager import RunManager
from tests.test_ui_mobile import DIST, browser  # noqa: F401  (the browser fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.waiting import until


@pytest.fixture
def app(tmp_path):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    seed_demo(tmp_path / "m.db", tmp_path / "repo")
    conn = db.connect(tmp_path / "m.db")
    conn.execute("INSERT INTO design_version (project_id, version, accepted, created_at) VALUES (?, 1, 0, ?)", (DEMO_ID, db.now()))
    conn.execute("UPDATE project SET current_phase = 'design' WHERE id = ?", (DEMO_ID,))
    conn.execute("UPDATE phase SET status = 'active' WHERE project_id = ? AND id = 'design'", (DEMO_ID,))
    conn.commit()
    conn.close()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(tmp_path / "m.db", ui_dist=DIST), host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    until(lambda: server.started, "the test server started", observe=lambda: f"started={server.started}")
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    t.join(timeout=5)


def test_a_version_without_screens_offers_no_approve_but_a_start(app, browser):  # noqa: F811
    page = browser.new_page()
    page.goto(f"{app}/#/p/{DEMO_ID}/design")
    page.get_by_text("No screens in this version").wait_for()
    assert page.get_by_role("button", name="Approve v1").is_disabled()
    assert page.get_by_text("Nothing to approve yet").is_visible()
    assert page.get_by_role("button", name="Start the design").is_enabled()
    page.close()


@pytest.mark.parametrize("case", ["an older version", "after the design phase"])
def test_a_start_is_offered_only_for_the_version_the_designer_would_fill(app, browser, tmp_path, case):  # noqa: F811
    conn = db.connect(tmp_path / "m.db")
    if case == "an older version":
        conn.execute("INSERT INTO design_version (project_id, version, accepted, created_at) VALUES (?, 2, 0, ?)",
                     (DEMO_ID, db.now()))
    else:
        conn.execute("UPDATE project SET current_phase = 'build' WHERE id = ?", (DEMO_ID,))
    conn.commit()
    conn.close()
    page = browser.new_page()
    page.goto(f"{app}/#/p/{DEMO_ID}/design")
    if case == "an older version":
        page.get_by_role("button", name="v1", exact=True).click()
        page.get_by_role("button", name="Approve v1").wait_for()
    page.get_by_text("Nothing to approve yet").wait_for()
    assert page.get_by_role("button", name="Start the design").count() == 0
    page.close()


@pytest.mark.parametrize("working", [True, False])
def test_a_live_designer_run_is_named_instead_of_a_start(app, browser, monkeypatch, working):  # noqa: F811
    monkeypatch.setattr(RunManager, "role_busy", lambda self, pid, role, or_idle=False: working or or_idle)
    page = browser.new_page()
    page.goto(f"{app}/#/p/{DEMO_ID}/design")
    page.get_by_text("Nothing to approve yet").wait_for()
    page.get_by_text("working or waiting" if working else "run is still open").wait_for()
    assert page.get_by_role("button", name="Start the design").count() == 0
    assert page.get_by_role("link", name="Open Runs").is_visible()
    page.close()
