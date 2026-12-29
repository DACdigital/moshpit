"""The Audit page names who decided a step, and the inbox who decided a decision; nobody is named when nothing says so.

Skipped when playwright, a browser or ui/dist is missing."""


import pytest

from moshpit import audit, db
from moshpit.flow import po
from tests.test_ui_audit import DIST
from tests.test_ui_mobile import PHONE, browser  # noqa: F401  (the browser fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page
from tests.ui_server import serve


# the "Answered by" of a decision, and the label its card shows
SIGNED = [("human", "Decided by you"), ("lead (autonomous)", "Decided by the lead"),
          ("po agent desk", "Decided by po agent desk"), ("", "Decided"),
          ("moshpit (covered by D-1)", "Decided by moshpit (covered by D-1)")]


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")

    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("approver")
    path = tmp / "m.db"
    seed_demo(path, tmp / "repo")
    conn = db.connect(path)
    try:
        conn.execute("UPDATE task SET status = 'done' WHERE project_id = ?", (DEMO_ID,))  # nothing to run at boot
        audit.record(conn, DEMO_ID, "old step", "task", "T-1", {}, actor_type="human", actor_id="po")
        with audit.approved("lead", "A-01"):
            audit.record(conn, DEMO_ID, "merged task", "task", "T-1", {}, actor_id="po")
        with audit.approved("auto", "D-1"):
            audit.record(conn, DEMO_ID, "covered step", "task", "T-1", {}, actor_id="po")
        conn.execute("INSERT INTO approval (project_id, id, uid, gate, title, payload, configured_mode, mode, status,"
                     " decided_by, decider_kind, created_at, decided_at) VALUES (?, 'AP-900', ?, 'risky',"
                     " 'Allow a covered command', ?, 'human', 'human', 'approved', 'lead', 'lead', ?, ?)",
                     (DEMO_ID, db.new_uid(), db.dumps({"covered_by": "D-1"}), db.now(), db.now()))
        conn.commit()
        project = dict(conn.execute("SELECT * FROM project WHERE id = ?", (DEMO_ID,)).fetchone())
        for by, _ in SIGNED:
            po.add(conn, project, f"Question by {by or 'nobody'}?", "Yes", by=by)
            conn.commit()
        late = po.add(conn, project, "Question by the follow-up?", "Yes", by="human", approval_id="AP-900")
        audit.record(conn, DEMO_ID, "late answer for the lead", "approval", "AP-900", {"decision": late["id"]})
        audit.record(conn, DEMO_ID, "amended brief", "approval", "AP-900", {"section": "scope"})
        conn.commit()
    finally:
        conn.close()
    with serve(create_app(path, ui_dist=DIST)) as base:
        yield base


@pytest.mark.parametrize("viewport", [PHONE, {"width": 1280, "height": 900}], ids=["phone", "desktop"])
def test_the_who_column_names_the_approver(browser, server, viewport):
    ctx = browser.new_context(viewport=viewport)
    page = ctx.new_page()
    try:
        page.goto(f"{server}/#/p/{DEMO_ID}/audit")
        step = page.locator("table.t tbody tr", has_text="merged task")
        step.wait_for()
        assert "moshpit" in step.inner_text() and "decided by the lead agent (A-01)" in step.inner_text()
        covered = page.locator("table.t tbody tr", has_text="covered step")
        assert "decided by moshpit (covered by D-1)" in covered.inner_text()
        assert "decided by" not in page.locator("table.t tbody tr", has_text="old step").inner_text()
    finally:
        close_page(page)
        ctx.close()


def test_a_covered_gates_card_does_not_name_the_lead(browser, server):
    ctx = browser.new_context(viewport=PHONE)
    page = ctx.new_page()
    try:
        page.goto(f"{server}/#/p/{DEMO_ID}/approvals")
        card = page.locator("article.pass", has_text="Allow a covered command")
        card.wait_for()
        assert "by moshpit (covered by D-1)" in card.inner_text() and "by lead" not in card.inner_text()
    finally:
        close_page(page)
        ctx.close()


def test_a_decision_card_names_who_decided(browser, server):
    ctx = browser.new_context(viewport=PHONE)
    page = ctx.new_page()
    try:
        page.goto(f"{server}/#/p/{DEMO_ID}/inbox")
        for by, label in SIGNED:
            card = page.locator(".card", has_text=f"Question by {by or 'nobody'}?")
            card.wait_for()
            assert card.locator(".rl").nth(1).text_content().strip() == label
    finally:
        close_page(page)
        ctx.close()


@pytest.mark.parametrize("viewport", [PHONE, {"width": 1280, "height": 900}], ids=["phone", "desktop"])
def test_a_decision_card_says_what_came_of_a_late_answer(browser, server, viewport):
    ctx = browser.new_context(viewport=viewport)
    page = ctx.new_page()
    try:
        page.goto(f"{server}/#/p/{DEMO_ID}/inbox")
        card = page.locator(".card", has_text="Question by the follow-up?")
        card.get_by_text("The lead was told. Brief changed: Scope.").wait_for()
        assert page.get_by_text("The lead was told.", exact=False).count() == 1
    finally:
        close_page(page)
        ctx.close()
