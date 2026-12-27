"""The Reviews view in a real browser, on a phone and on a desktop: start, the history and one review, read only.

Skipped when playwright, a browser or ui/dist is missing."""

import json

import pytest

from moshpit import appraisal_store, db
from tests.test_ui_compare import DIST, browser  # noqa: F401 - the browser fixture
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_server import serve

SIZES = {"phone": {"width": 390, "height": 844}, "desktop": {"width": 1280, "height": 800}}
FIGURES = {"role_id": "backend-dev", "tasks_done": 6, "first_pass": 0.5, "review_rounds": 1.5, "test_fail_rate": 0.25,
           "stuck": 1}
EVIDENCE = [{"id": "test:r1", "text": "tests fail: pytest -q <script>x</script>",
             "link": f"/p/{DEMO_ID}/outcomes?task=T-1"}]
REPORT = {
    "summary": "Checks failed before the work was called done.",
    "mvp": {"agent": "A-05", "reasons": [{"text": "Six tasks done.", "evidence": ["test:r1"]}]},
    "great": [{"agent": "A-05", "title": "Small commits", "why": "Easy to review.", "evidence": ["test:r1"],
               "proposal": None}],
    "problems": [{"agent": "A-05", "title": "Failing checks", "text": "Two checks failed.", "evidence": ["test:r1"],
                  "proposal": None}],
}


def add(path, state, subject="crew", report=None):
    c = db.connect(path)
    numbers = {"now": {"agents": {"A-05": FIGURES}, "roles": {}},
               "before": {"agents": {"A-05": {**FIGURES, "tasks_done": 4}}, "roles": {}}}
    aid = appraisal_store.add(c, DEMO_ID, subject, "7d", 1, 2, state, "kit", numbers,
                              {"entries": EVIDENCE, "agents": ["A-05"]})
    if report:
        c.execute("UPDATE appraisal SET report = ? WHERE id = ?", (json.dumps(report), aid))
        c.execute("INSERT INTO appraisal_proposal (project_id, appraisal_id, section, item, agent, kind, text, reason,"
                  " target, state) VALUES (?, ?, 'problems', 0, 'A-05', 'agent_text', 'Run the checks before done.',"
                  " 'Two checks failed.', 'test_fail_rate', 'open')", (DEMO_ID, aid))
    c.commit()
    c.close()
    return aid


@pytest.fixture
def server(tmp_path):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    seed_demo(tmp_path / "m.db", tmp_path / "repo")
    with serve(create_app(tmp_path / "m.db", ui_dist=DIST)) as base:  # reviews are added after: a start sweeps them
        yield f"{base}#/p/{DEMO_ID}", tmp_path / "m.db"


@pytest.fixture(params=list(SIZES))
def page(browser, request, server):  # noqa: F811 - after the server, so that it closes first
    ctx = browser.new_context(viewport=SIZES[request.param])
    yield ctx.new_page()
    ctx.close()


def fits(page):
    return page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_the_history_lists_every_review_and_one_opens(page, server):
    url, path = server
    add(path, "too_few")
    add(path, "failed", "A-05")
    done = add(path, "done", report=REPORT)
    page.goto(f"{url}/reviews")
    rows = page.locator("ul[aria-label='Reviews'] li")
    rows.first.wait_for()
    assert rows.count() == 3  # newest first
    first = rows.nth(0).inner_text()
    assert REPORT["summary"] in first and "1 open, 0 accepted, 0 rejected" in first and "MVP:" in first
    assert "failed" in rows.nth(1).inner_text().lower() and "too few" in rows.nth(2).inner_text().lower()
    assert fits(page)

    rows.nth(0).get_by_role("link").click()
    page.get_by_role("heading", name="Failing checks").wait_for()
    assert page.url.endswith(f"/reviews/{done}")
    headings = page.locator("h2").all_inner_texts()
    assert [h.lower() for h in headings] == ["most valuable agent", "what was great", "problems", "numbers"]
    assert page.get_by_text("Run the checks before done.").is_visible()
    assert page.get_by_text(EVIDENCE[0]["text"]).first.is_visible()  # as text, never as markup
    assert page.get_by_role("link", name=EVIDENCE[0]["text"]).first.get_attribute("href") == "#" + EVIDENCE[0]["link"]
    assert "6 (4)" in page.locator("table[aria-label='Numbers']").inner_text()
    assert page.get_by_role("button", name="Accept").count() == 0  # read only
    assert fits(page)


def test_the_button_says_that_a_review_is_running_and_about_whom(page, server):
    url, path = server
    aid = add(path, "running", "A-05")
    page.goto(f"{url}/reviews")
    button = page.get_by_role("button", name="A review is running:")
    button.wait_for()
    assert button.is_disabled() and "A-05" not in button.inner_text()  # by the name a person knows
    name = button.inner_text().split(":", 1)[1].strip()
    assert name and page.get_by_text(f"Writing the review of {name}").is_visible()
    page.get_by_label("Who").select_option("crew")
    assert button.is_disabled()  # off for every subject
    assert fits(page)

    c = db.connect(path)
    appraisal_store.end(c, DEMO_ID, aid, "failed")
    c.commit()
    c.close()
    page.reload()
    page.get_by_role("button", name="Start review").wait_for()
    assert page.get_by_role("button", name="Start review").is_enabled()


def test_a_start_with_too_little_done_is_listed(page, server):
    url, _ = server
    page.goto(f"{url}/reviews")
    page.get_by_label("Period").select_option("7d")
    page.get_by_role("button", name="Start review").click()
    page.locator("ul[aria-label='Reviews'] li").first.wait_for()
    assert "too few" in page.locator("ul[aria-label='Reviews'] li").first.inner_text().lower()


def test_the_agent_page_leads_to_its_reviews(page, server):
    url, _ = server
    page.goto(f"{url}/crew")
    page.locator(".card button.open").first.click()
    page.get_by_role("link", name="Reviews of this agent").click()
    page.get_by_label("Who").wait_for()
    assert page.get_by_label("Who").input_value().startswith("A-")


def test_a_refused_start_says_why_and_shows_the_running_review(page, server):
    url, path = server
    add(path, "running")  # somebody else's review
    stale = [True]  # the list as it was before that one began, until the click

    def listed(route):
        if route.request.method == "POST":
            stale[0] = False
        if route.request.method == "GET" and stale[0]:
            route.fulfill(json={"items": []})
        else:
            route.continue_()

    page.route("**/appraisals", listed)
    page.route("**/events*", lambda route: route.abort())  # no event makes the page read again
    read = []
    page.on("response", lambda r: read.append(r) if r.url.endswith("/appraisals") else None)
    page.goto(f"{url}/reviews")
    page.locator("text=No review yet").wait_for()
    while len(read) < 2:  # the page reads once more shortly after it opens
        page.wait_for_event("response")
    page.get_by_role("button", name="Start review").click()
    page.get_by_role("alert").filter(has_text="a review is running: of the whole crew").wait_for()
    page.get_by_role("button", name="A review is running: the whole crew").wait_for()


def test_the_review_writer_cannot_be_picked(page, server):
    url, path = server
    c = db.connect(path)
    c.execute("UPDATE agent SET role_id = 'appraiser', stage_name = 'Liner Notes' WHERE project_id = ? AND id = 'A-05'",
              (DEMO_ID,))
    c.commit()
    c.close()
    page.goto(f"{url}/reviews")
    page.get_by_role("button", name="Start review").wait_for()
    options = page.get_by_label("Who").locator("option")
    options.nth(1).wait_for(state="attached")
    assert "Liner Notes" not in options.all_inner_texts()


def make_writer(path):
    c = db.connect(path)
    role = dict(c.execute("SELECT * FROM role WHERE project_id = ? LIMIT 1", (DEMO_ID,)).fetchone())
    role.update(id="appraiser", uid="writer", name="Review writer")
    c.execute(f"INSERT INTO role ({','.join(role)}) VALUES ({','.join('?' * len(role))})", list(role.values()))
    c.execute("UPDATE agent SET role_id = 'appraiser', stage_name = 'Liner Notes' WHERE project_id = ? AND id = 'A-05'",
              (DEMO_ID,))
    c.commit()
    c.close()


@pytest.mark.parametrize("agent", ["A-05", "A-99"], ids=["the review writer", "no such agent"])
def test_a_link_to_nobody_to_review_starts_a_crew_review(page, server, agent):
    url, path = server
    make_writer(path)
    page.goto(f"{url}/reviews?agent={agent}")
    page.get_by_label("Who").locator("option").nth(1).wait_for(state="attached")
    assert page.get_by_label("Who").input_value() == "crew"
    with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/appraisals")) as sent:
        page.get_by_role("button", name="Start review").click()
    assert sent.value.post_data_json["subject"] == "crew"


def test_the_writers_dialog_has_no_link_to_reviews_of_it(page, server):
    url, path = server
    make_writer(path)
    page.goto(f"{url}/crew")
    page.locator(".card button.open", has_text="Liner Notes").click()
    page.get_by_text("Extra instructions").first.wait_for()  # the dialog has its data
    assert page.get_by_role("link", name="Reviews of this agent").count() == 0


def test_no_review_starts_before_the_agents_are_known(page, server):
    url, _ = server
    page.route(f"**/v1/projects/{DEMO_ID}", lambda route: route.abort())
    page.goto(f"{url}/reviews")
    page.locator("text=No review yet").wait_for()
    assert page.get_by_role("button", name="Start review").is_disabled()


def test_the_start_error_is_gone_after_a_look_at_a_review(page, server):
    url, path = server
    add(path, "done", report=REPORT)
    page.route("**/appraisals", lambda route: route.fulfill(
        status=409, json={"error": {"code": "AGENT_BUSY", "message": "the writer is busy"}})
        if route.request.method == "POST" else route.continue_())
    page.goto(f"{url}/reviews")
    page.get_by_role("button", name="Start review").click()
    page.get_by_role("alert").filter(has_text="the writer is busy").wait_for()
    page.locator("ul[aria-label='Reviews'] li a").first.click()
    page.get_by_role("link", name="All reviews").click()
    page.get_by_role("button", name="Start review").wait_for()
    assert page.get_by_role("alert").count() == 0


def test_the_reviewed_agent_is_marked_and_first_in_the_numbers(page, server):
    url, path = server
    aid = add(path, "done", "A-07", REPORT)
    c = db.connect(path)
    numbers = {"now": {"agents": {"A-05": FIGURES, "A-07": FIGURES}, "roles": {}}, "before": None}
    c.execute("UPDATE appraisal SET numbers = ? WHERE id = ?", (json.dumps(numbers), aid))
    c.commit()
    c.close()
    page.goto(f"{url}/reviews/{aid}")
    rows = page.locator("table[aria-label='Numbers'] tbody tr")
    rows.nth(1).wait_for()
    assert "(reviewed)" in rows.nth(0).inner_text() and "(reviewed)" not in rows.nth(1).inner_text()
