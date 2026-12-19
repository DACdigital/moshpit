"""The structured roadmap draft in a real browser: lanes and cards, "after" chips that highlight their target,
hostile agent text that stays text, the fallback to the Markdown draft, and a phone layout without overlap.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import socket
import threading

import pytest

from moshpit.flow import roadmap_draft
from tests.test_roadmap_draft_ui import ARCH
from tests.test_ui_mobile import DIST, browser  # noqa: F401  (the browser fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.waiting import until

IMG = '<img src=x onerror="window.hacked=1">'
LINK = "[x](javascript:window.hacked=1)"
HOSTILE = f"{IMG} {LINK}"


def item(i, title, **kw):
    return {"id": i, "title": title, "size": "M", "exit_check": f"{title} works", "after": [], "epics": [], **kw}


def draft(**over):
    p1 = {"id": "P1", "name": "Foundation", "goal": "Get the base running", "exit_check": "The base boots on a clean machine",
          "after": [], "items": [item("I1", "Login page", size="S"), item("I2", "Cart", size="L", after=["I1"], epics=["E-1"])]}
    p2 = {"id": "P2", "name": "Checkout", "goal": "Take an order", "exit_check": "An order is paid", "after": ["P1"],
          "items": [item("I3", "Payment", after=["I2"])]}
    return {"phases": [p1, p2], **over}


@pytest.fixture
def app(tmp_path):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    seed_demo(tmp_path / "m.db", tmp_path / "repo")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(tmp_path / "m.db", ui_dist=DIST), host="127.0.0.1", port=port,
                                           log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    until(lambda: server.started, "the test server started", observe=lambda: f"started={server.started}")
    yield f"http://127.0.0.1:{port}", tmp_path / "repo"
    server.should_exit = True
    t.join(timeout=5)


def store(repo, obj):
    assert roadmap_draft.write({"repo_path": str(repo)}, obj) == []


def open_roadmap(browser, base, width=1200):  # noqa: F811
    page = browser.new_page(viewport={"width": width, "height": 900})
    page.goto(f"{base}/#/p/{DEMO_ID}/roadmap")
    page.wait_for_selector("main.content *")
    return page


def test_phases_show_as_draft_lanes_with_cards(app, browser):  # noqa: F811
    base, repo = app
    store(repo, draft())
    page = open_roadmap(browser, base)
    page.locator("section.draft-lane").first.wait_for()
    lanes = page.locator("section.draft-lane")
    assert lanes.count() == 2
    assert lanes.nth(0).inner_text().index("Foundation") >= 0
    first = lanes.nth(0)
    assert "Get the base running" in first.inner_text()
    assert first.locator(".pill", has_text="Draft").count() == 1
    assert lanes.nth(1).locator(".pill", has_text="Draft").count() == 1
    assert first.locator(".draft-exit").inner_text() == "The base boots on a clean machine"
    cards = first.locator(".draft-card")
    assert cards.count() == 2
    assert "Login page" in cards.nth(0).inner_text() and "Login page works" in cards.nth(0).inner_text()
    assert cards.nth(0).locator(".draft-size").inner_text() == "S"
    assert cards.nth(1).locator(".draft-size").inner_text() == "L"
    assert "E-1" in cards.nth(1).inner_text()
    head = page.inner_text("main.content")
    assert "Replaced when the planner writes the roadmap" in head
    assert page.locator(".draft-head .pill", has_text="Draft").count() == 1
    page.close()


def test_the_exit_check_shows_in_full_on_tap(app, browser):  # noqa: F811
    base, repo = app
    long = "x" * 250
    d = draft()
    d["phases"][0]["exit_check"] = long
    store(repo, d)
    page = open_roadmap(browser, base)
    page.locator(".draft-exit").first.wait_for()
    box = page.locator(".draft-exit").first
    assert box.evaluate("e => e.scrollHeight <= e.clientHeight + 1")  # one line
    assert page.locator(".draft-exit-full").count() == 0
    box.click()
    assert page.locator(".draft-exit-full").first.inner_text() == f"Exit check: {long}"
    page.close()


def test_an_after_chip_highlights_its_target(app, browser):  # noqa: F811
    base, repo = app
    store(repo, draft())
    page = open_roadmap(browser, base)
    page.locator(".draft-card").first.wait_for()
    chip = page.locator("[data-draft-id='I2'] button.chip")
    assert chip.text_content() == "after I1"
    assert page.locator(".draft-hl").count() == 0
    chip.click()
    assert page.locator(".draft-hl").count() == 1
    assert page.locator("[data-draft-id='I1'].draft-hl").count() == 1
    page.locator("[data-draft-id='P2'] > .draft-lane-head button.chip").click()  # a phase target
    assert page.locator("[data-draft-id='P1'].draft-hl").count() == 1
    assert page.locator(".draft-hl").count() == 1
    page.locator("[data-draft-id='P2'] > .draft-lane-head button.chip").click()  # again: off
    assert page.locator(".draft-hl").count() == 0
    page.close()


def test_hostile_text_in_every_field_stays_text(app, browser):  # noqa: F811
    base, repo = app
    hostile = draft()
    # the format allows these characters; every text field carries them
    p = hostile["phases"][0]
    short = '<img src=x onerror=window.hacked=1>[a](javascript:1)'  # the name cap is 60 characters
    p["name"], p["goal"], p["exit_check"] = short, HOSTILE, HOSTILE
    p["items"][0].update(title=short, exit_check=HOSTILE)
    p["items"][1]["epics"] = ["a.b"]
    store(repo, hostile)
    page = open_roadmap(browser, base)
    page.locator(".draft-card").first.wait_for()
    body = page.inner_text("main.content")
    assert IMG in body and LINK in body and short in body
    assert body.count(short) == 2  # the phase name and the item title
    assert page.evaluate("window.hacked") is None
    assert page.locator("main.content img, main.content script, main.content a").count() == 0
    page.close()


@pytest.mark.parametrize("value", ["http://evil.example/x", "javascript:window.hacked=1", "data:text/html,<b>x</b>"])
def test_an_epics_value_is_never_a_link(app, browser, value):  # noqa: F811
    """The server's format only lets ids through, so the hostile value is put into the API answer in the browser:
    the page must hold up even if the server's check is ever loosened."""
    import json

    base, repo = app
    store(repo, draft())

    def tamper(route):
        body = route.fetch().json()
        body["draft_structured"]["phases"][0]["items"][1]["epics"] = [value]
        route.fulfill(content_type="application/json", body=json.dumps(body))

    page = browser.new_page(viewport={"width": 1200, "height": 900})
    page.route("**/roadmap/view*", tamper)
    page.goto(f"{base}/#/p/{DEMO_ID}/roadmap")
    page.locator(".draft-card").first.wait_for()
    assert value in page.inner_text("main.content")
    assert page.locator("main.content a").count() == 0
    assert page.evaluate("window.hacked") is None
    page.close()


def test_without_a_structured_draft_the_markdown_blocks_show(app, browser):  # noqa: F811
    base, repo = app
    d = repo / ".moshpit" / "discovery"
    d.mkdir(parents=True, exist_ok=True)
    (d / "architecture.md").write_text(ARCH)
    page = open_roadmap(browser, base)
    page.get_by_text("Login page").first.wait_for()
    assert page.locator("section.draft-lane").count() == 0
    assert "Phase 1" in page.inner_text("main.content")
    store(repo, draft())  # the structured draft wins over the blocks
    page.reload()
    page.locator("section.draft-lane").first.wait_for()
    assert "Phase 1" not in page.inner_text("main.content")
    page.close()


def test_no_draft_shows_the_empty_state(app, browser):  # noqa: F811
    base, _ = app
    page = open_roadmap(browser, base)
    page.get_by_text("No roadmap yet").wait_for()
    assert page.locator("section.draft-lane").count() == 0
    page.close()


@pytest.mark.parametrize("width", [360, 400])
def test_phone_layout_has_no_overlap_and_no_page_scroll(app, browser, width):  # noqa: F811
    base, repo = app
    d = draft()
    long = "w" * 60
    d["phases"][0].update(name=long, goal="g " * 140, exit_check="e " * 140)
    d["phases"][0]["items"][0].update(title="t" * 80, exit_check="c " * 140)
    d["phases"][0]["items"][1]["after"] = ["I1"]
    store(repo, d)
    page = open_roadmap(browser, base, width)
    page.locator(".draft-card").first.wait_for()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    # every card, lane title and chip stays inside its lane, and no two cards of a lane overlap
    bad = page.evaluate("""() => {
      const out = [];
      for (const lane of document.querySelectorAll('section.draft-lane')) {
        const L = lane.getBoundingClientRect();
        const cards = [...lane.querySelectorAll('.draft-card')].map(c => c.getBoundingClientRect());
        for (const el of lane.querySelectorAll('.draft-card, .chip, h2, .pill')) {
          const r = el.getBoundingClientRect();
          if (r.right > L.right + 1 || r.left < L.left - 1) out.push('outside ' + el.className);
        }
        for (let i = 1; i < cards.length; i++) if (cards[i].top < cards[i - 1].bottom - 1) out.push('cards overlap');
      }
      return out;
    }""")
    assert bad == []
    page.close()
