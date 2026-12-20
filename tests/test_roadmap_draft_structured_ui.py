"""The structured roadmap draft in a real browser, as a graph: one node per item, one arrow per "after", one column
per phase, tap to highlight, a list view for screen readers, hostile agent text that stays text, the fallback to
the Markdown draft, and a phone layout whose graph scrolls inside its own box.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import json
import socket
import threading

import pytest

from moshpit.flow import roadmap_draft
from tests.test_roadmap_draft_ui import ARCH
from tests.test_ui_mobile import DIST, BaseUrl, browser  # noqa: F401  (the browser fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.waiting import until

IMG = '<img src=x onerror="window.hacked=1">'
LINK = "[x](javascript:window.hacked=1)"
HOSTILE = f"{IMG} {LINK}"


def item(i, title=None, **kw):
    title = title or f"Item {i}"
    return {"id": i, "title": title, "size": "M", "exit_check": f"{title} works", "after": [], "epics": [], **kw}


def draft():
    p1 = {"id": "P1", "name": "Foundation", "goal": "Get the base running", "exit_check": "The base boots on a clean machine",
          "after": [], "items": [item("I1", "Login page", size="S"), item("I2", "Cart", size="L", after=["I1"], epics=["E-1"])]}
    p2 = {"id": "P2", "name": "Checkout", "goal": "Take an order", "exit_check": "An order is paid", "after": ["P1"],
          "items": [item("I3", "Payment", after=["I2"]), item("I4", "Receipt", after=["I1", "I2"])]}
    return {"phases": [p1, p2]}


def big_draft():
    """8 phases of 5 items: the size caps (8 phases, 40 items); every item waits for the one before it."""
    phases, prev, n = [], None, 0
    for p in range(8):
        items = []
        for _ in range(5):
            n += 1
            items.append(item(f"I{n}", f"Item number {n} with a fairly long title to wrap", after=[prev] if prev else []))
            prev = f"I{n}"
        phases.append({"id": f"P{p}", "name": f"Phase {p}", "goal": "g " * 100, "exit_check": "e " * 100,
                       "after": [f"P{p - 1}"] if p else [], "items": items})
    return {"phases": phases}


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
    application = create_app(tmp_path / "m.db", ui_dist=DIST)
    server = uvicorn.Server(uvicorn.Config(application, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    until(lambda: server.started, "the test server started", observe=lambda: f"started={server.started}")
    base = BaseUrl(f"http://127.0.0.1:{port}")
    base.app = application
    yield base, tmp_path / "repo"
    server.should_exit = True
    t.join(timeout=5)


def store(repo, obj):
    assert roadmap_draft.write({"repo_path": str(repo)}, obj) == []


# What playwright says when the page is closed while a refresh is still in flight. Nothing else is ignored.
GONE = ("Response has been disposed", "Target page, context or browser has been closed")


def tampered(change):
    """A route handler that changes the server's roadmap answer with `change(body)`. Only a closed page (the
    messages in GONE) is ignored; any other error is raised."""
    from playwright.sync_api import Error

    def handler(route):
        try:
            body = route.fetch().json()
            change(body)
            route.fulfill(content_type="application/json", body=json.dumps(body))
        except Error as e:
            if not any(text in str(e) for text in GONE):
                raise

    return handler


def open_roadmap(browser, base, width=1200):  # noqa: F811
    page = browser.new_page(viewport={"width": width, "height": 900})
    base.login(page)  # the API wants the session cookie, as a person's browser has it
    page.goto(f"{base}/#/p/{DEMO_ID}/roadmap")
    page.wait_for_selector("main.content *")
    return page


def ids(page, selector):
    return sorted(page.eval_on_selector_all(selector, "els => els.map(e => e.dataset.draftId)"))


def edges(page):
    return sorted(page.eval_on_selector_all("svg.dg-edges path.dg-edge", "els => els.map(e => e.dataset.from + '>' + e.dataset.to)"))


def test_one_node_per_item_and_one_arrow_per_after(app, browser):  # noqa: F811
    base, repo = app
    store(repo, draft())
    page = open_roadmap(browser, base)
    page.locator(".dg-node").first.wait_for()
    assert ids(page, ".dg-node") == ["I1", "I2", "I3", "I4"]
    assert ids(page, ".dg-head") == ["P1", "P2"]
    assert edges(page) == ["I1>I2", "I1>I4", "I2>I3", "I2>I4", "P1>P2"]
    assert "Login page" in page.locator(".dg-node[data-draft-id='I1']").inner_text()
    assert page.locator(".dg-node[data-draft-id='I2'] .dg-size").inner_text() == "L"
    # an arrow starts at the right edge of its source and ends at the left edge of its target
    ok = page.evaluate("""() => {
      const r = (id) => document.querySelector(`[data-draft-id="${id}"]`).getBoundingClientRect();
      const svg = document.querySelector('svg.dg-edges').getBoundingClientRect();
      const bad = [];
      for (const p of document.querySelectorAll('svg.dg-edges path.dg-edge')) {
        const a = r(p.dataset.from), b = r(p.dataset.to);
        const len = p.getTotalLength(), s = p.getPointAtLength(0), e = p.getPointAtLength(len);
        const sx = s.x + svg.left, sy = s.y + svg.top, ex = e.x + svg.left, ey = e.y + svg.top;
        if (Math.abs(sx - a.right) > 2 || sy < a.top - 2 || sy > a.bottom + 2) bad.push('start ' + p.dataset.from);
        const same = Math.abs(a.left - b.left) < 2;  // inside one column the arrow comes back in at the right edge
        if (Math.abs(ex - (same ? b.right : b.left)) > 6 || ey < b.top - 2 || ey > b.bottom + 2) bad.push('end ' + p.dataset.to);
      }
      return bad;
    }""")
    assert ok == []
    page.close()


def test_phases_are_columns_in_order_with_a_draft_label_each(app, browser):  # noqa: F811
    base, repo = app
    store(repo, draft())
    page = open_roadmap(browser, base)
    page.locator(".dg-node").first.wait_for()

    def left(i):
        return page.evaluate(f"document.querySelector(\"[data-draft-id='{i}']\").getBoundingClientRect().left")

    assert left("P1") < left("P2") and left("I1") < left("I3")
    assert left("I1") == left("I2") and left("I3") == left("I4")  # one column per phase
    for pid in ("P1", "P2"):
        head = page.locator(f".dg-head[data-draft-id='{pid}']")
        assert head.locator(".pill", has_text="Draft").count() == 1
    assert "Get the base running" in page.locator(".dg-head[data-draft-id='P1']").inner_text()
    assert page.locator(".dg-head[data-draft-id='P1'] .dg-exit").inner_text() == "The base boots on a clean machine"
    assert page.locator(".draft-head .pill", has_text="Draft").count() == 1
    assert "Replaced when the planner writes the roadmap" in page.inner_text("main.content")
    page.close()


def test_tap_highlights_what_it_waits_on_and_what_waits_on_it(app, browser):  # noqa: F811
    base, repo = app
    store(repo, draft())
    page = open_roadmap(browser, base)
    page.locator(".dg-node").first.wait_for()
    assert page.locator(".dg-detail").count() == 0
    page.locator(".dg-node[data-draft-id='I2']").click()
    assert ids(page, ".dg-node.dg-up") == ["I1"]
    assert ids(page, ".dg-node.dg-down") == ["I3", "I4"]
    assert ids(page, ".dg-node.dg-dim") == []  # the chosen node and its neighbours are the whole graph here
    detail = page.locator(".dg-detail").inner_text()
    for text in ("Cart", "Cart works", "L", "E-1", "Login page"):
        assert text in detail
    page.locator(".dg-node[data-draft-id='I3']").click()
    assert ids(page, ".dg-node.dg-up") == ["I2"] and ids(page, ".dg-node.dg-down") == []
    assert ids(page, ".dg-node.dg-dim") == ["I1", "I4"]
    assert page.locator(".dg-edge.dg-hot").count() == 1
    page.locator(".dg-node[data-draft-id='I3']").click()  # again: off
    assert page.locator(".dg-detail").count() == 0 and page.locator(".dg-up, .dg-down, .dg-dim").count() == 0
    page.close()


def test_escape_clears_and_enter_selects(app, browser):  # noqa: F811
    base, repo = app
    store(repo, draft())
    page = open_roadmap(browser, base)
    node = page.locator(".dg-node[data-draft-id='I2']")
    node.wait_for()
    node.focus()
    page.keyboard.press("Enter")
    assert page.locator(".dg-detail").count() == 1
    page.keyboard.press("Escape")
    assert page.locator(".dg-detail").count() == 0 and page.locator(".dg-up, .dg-down, .dg-dim").count() == 0
    page.close()


def test_a_phase_header_opens_the_full_exit_check(app, browser):  # noqa: F811
    base, repo = app
    long = "x" * 250
    d = draft()
    d["phases"][0]["exit_check"] = long
    store(repo, d)
    page = open_roadmap(browser, base)
    head = page.locator(".dg-head[data-draft-id='P1']")
    head.wait_for()
    assert head.locator(".dg-exit").evaluate("e => e.scrollWidth > e.clientWidth || e.scrollHeight <= e.clientHeight + 1")
    head.click()
    assert long in page.locator(".dg-detail").inner_text()
    page.close()


def test_the_list_view_has_every_item_and_is_the_reader_fallback(app, browser):  # noqa: F811
    base, repo = app
    store(repo, draft())
    page = open_roadmap(browser, base)
    page.locator(".dg-node").first.wait_for()
    assert page.locator("svg.dg-edges").get_attribute("aria-hidden") == "true"
    page.get_by_role("button", name="List", exact=True).click()
    lst = page.locator(".dg-list")
    lst.wait_for()
    text = lst.inner_text()
    for t in ("Foundation", "Checkout", "Login page", "Cart", "Payment", "Receipt"):
        assert t in text
    assert "after Login page" in text and "after Cart" in text and "after Foundation" in text
    assert page.locator(".dg-node").count() == 0 or not page.locator(".dg-box").is_visible()
    page.get_by_role("button", name="Graph", exact=True).click()
    assert page.locator(".dg-node").count() == 4
    page.close()


def test_hostile_text_in_every_field_stays_text(app, browser):  # noqa: F811
    base, repo = app
    hostile = draft()
    short = '<img src=x onerror=window.hacked=1>[a](javascript:1)'  # the name cap is 60 characters
    p = hostile["phases"][0]
    p["name"], p["goal"], p["exit_check"] = short, HOSTILE, HOSTILE
    p["items"][0].update(title="<script>window.hacked=1</script>", exit_check=HOSTILE)
    p["items"][1].update(title="</text><a href=javascript:1>x</a>", exit_check="javascript:window.hacked=1")
    store(repo, hostile)
    page = open_roadmap(browser, base)
    page.locator(".dg-node").first.wait_for()
    assert "<script>window.hacked=1</script>" in page.locator(".dg-node[data-draft-id='I1']").inner_text()
    assert "</text><a href=javascript:1>x</a>" in page.locator(".dg-node[data-draft-id='I2']").inner_text()
    assert short in page.locator(".dg-head[data-draft-id='P1']").inner_text()
    page.locator(".dg-node[data-draft-id='I1']").click()
    detail = page.locator(".dg-detail").inner_text()
    assert IMG in detail and LINK in detail
    page.locator(".dg-head[data-draft-id='P1']").click()
    assert IMG in page.locator(".dg-detail").inner_text()
    page.get_by_role("button", name="List", exact=True).click()
    assert "<script>window.hacked=1</script>" in page.locator(".dg-list").inner_text()
    assert page.evaluate("window.hacked") is None
    assert page.locator("main.content img, main.content script, main.content a").count() == 0
    assert page.locator("svg a, svg script, svg foreignObject").count() == 0
    page.close()


@pytest.mark.parametrize("value", ["http://evil.example/x", "javascript:window.hacked=1", "data:text/html,<b>x</b>"])
def test_an_epics_value_is_never_a_link(app, browser, value):  # noqa: F811
    """The server's format only lets ids through, so the hostile value is put into the API answer in the browser:
    the page must hold up even if the server's check is ever loosened."""
    base, repo = app
    store(repo, draft())

    def change(body):
        body["draft_structured"]["phases"][0]["items"][1]["epics"] = [value]

    page = browser.new_page(viewport={"width": 1200, "height": 900})
    base.login(page)
    page.route("**/roadmap/view*", tampered(change))
    page.goto(f"{base}/#/p/{DEMO_ID}/roadmap")
    page.locator(".dg-node[data-draft-id='I2']").click()
    assert value in page.locator(".dg-detail").inner_text()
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
    assert page.locator(".dg-node").count() == 0
    assert "Phase 1" in page.inner_text("main.content")
    store(repo, draft())  # the structured draft wins over the blocks
    page.reload()
    page.locator(".dg-node").first.wait_for()
    assert "Phase 1" not in page.inner_text("main.content")
    page.close()


def test_no_draft_shows_the_empty_state(app, browser):  # noqa: F811
    base, _ = app
    page = open_roadmap(browser, base)
    page.get_by_text("No roadmap yet").wait_for()
    assert page.locator(".dg-node").count() == 0
    page.close()


@pytest.mark.parametrize("width", [360, 400])
def test_phone_the_graph_scrolls_inside_its_box_and_the_page_does_not(app, browser, width):  # noqa: F811
    base, repo = app
    store(repo, big_draft())
    page = open_roadmap(browser, base, width)
    page.locator(".dg-node").first.wait_for()
    assert page.evaluate("document.scrollingElement.scrollWidth <= window.innerWidth")
    box = page.locator(".dg-box")
    assert box.evaluate("e => e.scrollWidth > e.clientWidth")  # wider than the phone, so it scrolls in the box
    assert box.evaluate("e => getComputedStyle(e).overflowX") in ("auto", "scroll")
    box.evaluate("e => { e.scrollLeft = e.scrollWidth }")
    assert box.evaluate("e => e.scrollLeft") > 0
    assert page.evaluate("document.scrollingElement.scrollWidth <= window.innerWidth")
    page.close()


def test_a_column_is_ordered_by_dependency_not_by_file_order(app, browser):  # noqa: F811
    base, repo = app
    d = {"phases": [{"id": "P1", "name": "Only", "goal": "g", "exit_check": "e", "after": [],
                     "items": [item("z"), item("a"), item("m", after=["a"]), item("k", after=["m"])]}]}
    store(repo, d)
    page = open_roadmap(browser, base)
    page.locator(".dg-node").first.wait_for()
    order = page.eval_on_selector_all(".dg-node", "els => els.sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top)"
                                      ".map(e => e.dataset.draftId)")
    assert order == ["a", "z", "m", "k"]
    page.close()


def crossings(page):
    """Every arrow (same column, next column, skipping columns; item and phase arrows) that runs through any node
    or phase header box, sampled along the path."""
    return page.evaluate("""() => {
      const svg = document.querySelector('svg.dg-edges').getBoundingClientRect();
      const boxes = [...document.querySelectorAll('.dg-node, .dg-head')].map(n => n.getBoundingClientRect());
      const out = [];
      for (const p of document.querySelectorAll('svg.dg-edges path.dg-edge')) {
        const len = p.getTotalLength();
        for (let i = 0; i <= 120; i++) {
          const q = p.getPointAtLength(len * i / 120), x = q.x + svg.left, y = q.y + svg.top;
          if (boxes.some(r => x > r.left + 1 && x < r.right - 1 && y > r.top + 1 && y < r.bottom - 1)) { out.push(p.dataset.from + '>' + p.dataset.to); break; }
        }
      }
      return out;
    }""")


def endpoint_problems(page):
    """Arrows that do not start at the right edge of their source or end on their target (left edge across columns,
    right edge inside one column), at the height of the box."""
    return page.evaluate("""() => {
      const r = (id) => document.querySelector(`[data-draft-id="${id}"]`).getBoundingClientRect();
      const svg = document.querySelector('svg.dg-edges').getBoundingClientRect();
      const bad = [];
      for (const p of document.querySelectorAll('svg.dg-edges path.dg-edge')) {
        const a = r(p.dataset.from), b = r(p.dataset.to);
        const s = p.getPointAtLength(0), e = p.getPointAtLength(p.getTotalLength());
        const sx = s.x + svg.left, sy = s.y + svg.top, ex = e.x + svg.left, ey = e.y + svg.top;
        const same = Math.abs(a.left - b.left) < 2;
        if (Math.abs(sx - a.right) > 2 || sy < a.top - 2 || sy > a.bottom + 2) bad.push('start ' + p.dataset.from);
        if (Math.abs(ex - (same ? b.right : b.left)) > 6 || ey < b.top - 2 || ey > b.bottom + 2) bad.push('end ' + p.dataset.to);
      }
      return bad;
    }""")


def skip_draft():
    """Three columns, the middle one full (12 items): arrows from the first column to the third must go around it.
    The third phase also waits for the first (a phase arrow that skips a column)."""
    mid = [item(f"M{k}", after=["A1"] if k == 0 else []) for k in range(12)]
    return {"phases": [
        {"id": "P1", "name": "First", "goal": "g", "exit_check": "e", "after": [], "items": [item("A1"), item("A2"), item("A3", after=["A1"])]},
        {"id": "P2", "name": "Middle", "goal": "g", "exit_check": "e", "after": ["P1"], "items": mid},
        {"id": "P3", "name": "Last", "goal": "g", "exit_check": "e", "after": ["P2", "P1"],
         "items": [item("Z1", after=["A1", "M5"]), item("Z2", after=["A2"]), item("Z3", after=["A1", "A2", "A3"])]},
    ]}


def test_arrows_that_skip_a_column_go_around_the_nodes_in_it(app, browser):  # noqa: F811
    base, repo = app
    d = skip_draft()
    store(repo, d)
    page = open_roadmap(browser, base)
    page.locator(".dg-node").first.wait_for()
    assert page.locator(".dg-node").count() == 18
    assert len(edges(page)) == 11 and "A1>Z1" in edges(page) and "P1>P3" in edges(page)
    assert crossings(page) == []
    assert endpoint_problems(page) == []
    page.close()


def test_a_repeated_after_is_one_arrow(app, browser):  # noqa: F811
    base, repo = app
    store(repo, draft())

    def change(body):
        phases = body["draft_structured"]["phases"]
        phases[0]["items"][1]["after"] = ["I1", "I1"]
        phases[1]["after"] = ["P1", "P1"]

    page = browser.new_page(viewport={"width": 1200, "height": 900})
    base.login(page)
    page.route("**/roadmap/view*", tampered(change))
    page.goto(f"{base}/#/p/{DEMO_ID}/roadmap")
    page.locator(".dg-node").first.wait_for()
    assert edges(page) == ["I1>I2", "I1>I4", "I2>I3", "I2>I4", "P1>P2"]
    page.close()


def test_same_column_arrows_stay_out_of_the_node_boxes_and_apart(app, browser):  # noqa: F811
    base, repo = app
    d = {"phases": [{"id": "P1", "name": "Only", "goal": "g", "exit_check": "e", "after": [], "items": [
        item("a"), item("b", after=["a"]), item("c", after=["a", "b"]), item("d", after=["a", "c"]), item("e", after=["b", "d"])]}]}
    store(repo, d)
    page = open_roadmap(browser, base)
    page.locator(".dg-node").first.wait_for()
    assert len(edges(page)) == 7
    assert crossings(page) == []
    # each arrow has its own lane: the farthest x each arrow reaches differs between arrows that overlap in height
    reach = page.evaluate("""() => {
      const m = {};
      for (const p of document.querySelectorAll('svg.dg-edges path.dg-edge.item')) {  // all of them are in one column here
        let mx = 0; const len = p.getTotalLength();
        for (let i = 0; i <= 40; i++) mx = Math.max(mx, p.getPointAtLength(len * i / 40).x);
        m[p.dataset.from + p.dataset.to] = Math.round(mx);
      }
      return m;
    }""")
    assert len(set(reach.values())) == len(reach)
    page.close()


def thirty_draft():
    """6 phases of 5 items, arrows inside a column and across columns."""
    phases, n = [], 0
    for p in range(6):
        items = []
        for k in range(5):
            n += 1
            after = []
            if k:
                after.append(f"I{n - 1}")
            if k > 1:
                after.append(f"I{n - 2}")
            if p and k % 2 == 0:
                after.append(f"I{n - 5}")  # the item at the same place in the phase before
            if p > 1 and k == 4:
                after.append(f"I{n - 10}")  # an arrow that skips a column
            items.append(item(f"I{n}", f"Task {n}", after=after))
        phases.append({"id": f"P{p}", "name": f"Phase {p}", "goal": "goal", "exit_check": "exit",
                       "after": [f"P{p - 1}"] if p else [], "items": items})
    return {"phases": phases}


@pytest.mark.parametrize("width", [360, 400])
def test_thirty_items_in_six_phases_on_a_phone(app, browser, width):  # noqa: F811
    base, repo = app
    d = thirty_draft()
    store(repo, d)
    expected = sum(len(i["after"]) for p in d["phases"] for i in p["items"]) + sum(len(p["after"]) for p in d["phases"])
    page = open_roadmap(browser, base, width)
    page.locator(".dg-node").first.wait_for()
    assert page.locator(".dg-node").count() == 30
    assert len(edges(page)) == expected
    assert page.evaluate("document.scrollingElement.scrollWidth <= window.innerWidth")
    assert page.locator(".dg-box").evaluate("e => e.scrollWidth > e.clientWidth")
    assert crossings(page) == []
    assert endpoint_problems(page) == []
    bad = page.evaluate("""() => {
      const rs = [...document.querySelectorAll('.dg-node, .dg-head')].map(e => e.getBoundingClientRect());
      let n = 0;
      for (let i = 0; i < rs.length; i++) for (let j = i + 1; j < rs.length; j++) {
        const a = rs[i], b = rs[j];
        if (a.left < b.right - 1 && b.left < a.right - 1 && a.top < b.bottom - 1 && b.top < a.bottom - 1) n++;
      }
      return n;
    }""")
    assert bad == 0
    page.close()


def test_forty_items_in_eight_phases_do_not_overlap(app, browser):  # noqa: F811
    base, repo = app
    store(repo, big_draft())
    page = open_roadmap(browser, base)
    page.locator(".dg-node").first.wait_for()
    assert page.locator(".dg-node").count() == 40 and page.locator(".dg-head").count() == 8
    assert len(edges(page)) == 39 + 7
    bad = page.evaluate("""() => {
      const els = [...document.querySelectorAll('.dg-node, .dg-head')];
      const rs = els.map(e => e.getBoundingClientRect());
      const out = [];
      for (let i = 0; i < rs.length; i++) for (let j = i + 1; j < rs.length; j++) {
        const a = rs[i], b = rs[j];
        if (a.left < b.right - 1 && b.left < a.right - 1 && a.top < b.bottom - 1 && b.top < a.bottom - 1) out.push(i + ':' + j);
      }
      return out;
    }""")
    assert bad == []
    page.close()
