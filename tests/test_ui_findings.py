"""The project page lists the shared findings with their state, and a person drops one with a reason.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import pytest

from moshpit import db
from tests.test_ui_add_agent import DIST, browser  # noqa: F401  (browser is a fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_server import serve


@pytest.fixture
def project(tmp_path):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    path, repo = tmp_path / "m.db", tmp_path / "repo"
    seed_demo(path, repo)
    conn = db.connect(path)
    try:
        conn.execute("UPDATE task SET status = 'done' WHERE project_id = ?", (DEMO_ID,))
        conn.execute("INSERT INTO team_finding (project_id, id, task_id, run_id, agent_id, fact, checked, files,"
                     " created_at) VALUES (?, 'F-1', 'T-1', 'r', 'a', 'the parser wants <b>UTF-8</b>', 'ran it',"
                     " '[\"a.py\"]', '2026-01-01T00:00:00+00:00')", (DEMO_ID,))
        conn.commit()
    finally:
        conn.close()
    with serve(create_app(path, ui_dist=DIST), join_timeout=10) as base:
        yield f"{base}/#/p/{DEMO_ID}"


def test_the_run_page_says_which_findings_the_builder_was_shown(browser, project, tmp_path):  # noqa: F811
    conn = db.connect(tmp_path / "m.db")
    try:
        rid = conn.execute("SELECT id FROM run WHERE project_id = ? ORDER BY id LIMIT 1", (DEMO_ID,)).fetchone()[0]
        conn.execute("INSERT INTO run_event (project_id, run_id, seq, uid, ts, kind, payload, created_at) SELECT ?, ?,"
                     " COALESCE(MAX(seq), 0) + 1, 'e-shown', '2026-01-01T00:00:00+00:00', 'system', ?,"
                     " '2026-01-01T00:00:00+00:00' FROM run_event WHERE project_id = ? AND run_id = ?",
                     (DEMO_ID, rid, '{"event": "team_findings_shown", "ids": ["F-1", "F-7"]}', DEMO_ID, rid))
        conn.commit()
    finally:
        conn.close()
    page = browser.new_page()
    try:
        page.goto(f"{project}/runs/{rid}")
        card = page.get_by_role("region", name="Findings shown to this builder")
        card.get_by_text("the parser wants <b>UTF-8</b>", exact=False).wait_for()
        assert "F-7" in card.inner_text()
        page.get_by_text("shared findings shown to the builder: F-1, F-7").wait_for()
    finally:
        page.close()


def test_a_person_reads_a_finding_and_drops_it(browser, project):  # noqa: F811
    page = browser.new_page()
    try:
        page.goto(project)
        card = page.get_by_role("region", name="Finding F-1")
        card.wait_for()
        text = card.inner_text()
        for part in ("the parser wants <b>UTF-8</b>", "ran it", "a.py", "T-1"):
            assert part in text
        assert "not merged" in text.lower()
        card.get_by_role("button", name="Drop").click()
        confirm = card.get_by_role("button", name="Drop finding")
        assert confirm.is_disabled()
        card.get_by_label("Why drop it").fill("not true")
        confirm.click()
        card.get_by_text("not true", exact=False).wait_for()
        assert "dropped" in card.inner_text().lower()
        assert card.get_by_role("button", name="Drop").count() == 0
    finally:
        page.close()


def test_long_words_do_not_widen_a_phone_page(browser, project, tmp_path):  # noqa: F811
    conn = db.connect(tmp_path / "m.db")
    try:
        conn.execute("UPDATE team_finding SET fact = ?, checked = ?", ("a_very_long_name_" * 17, "tests/a_long_path_" * 8))
        conn.commit()
    finally:
        conn.close()
    page = browser.new_page(viewport={"width": 390, "height": 844})
    try:
        page.goto(project)
        card = page.get_by_role("region", name="Finding F-1")
        card.get_by_role("button", name="Drop").click()
        card.get_by_label("Why drop it").wait_for()
        assert card.evaluate("e => e.scrollWidth <= e.clientWidth")
    finally:
        page.close()
