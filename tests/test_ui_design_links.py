"""Design review in a real browser: "Make it clickable" sends the designer the request, both ways of asking for
changes take an open approval card away, a dead link is named, and a screen opens in a tab where its links work.

Skipped when playwright, a browser or ui/dist is missing."""

import httpx
import pytest

from moshpit.flow import design
from tests import command_store
from tests.flow_env import make_api
from tests.test_ui_mobile import DIST, browser  # noqa: F401  (the browser fixture)
from tests.ui_server import serve
from tests.waiting import WAIT_S

PID = "demo"
HOME = "<html><head><title>home screen</title></head><body><a href='cart.html'>To the cart</a></body></html>"
CART = ("<html><head><title>cart screen</title></head><body><a href='home.html'>Back home</a>"
        "<a href='payment.html'>Pay</a></body></html>")


@pytest.fixture
def app(tmp_path, repo, monkeypatch):
    """The flow with fake agents on a real port: the browser and the test talk to the same server."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    client, f = make_api(tmp_path, repo, monkeypatch)
    asked = []

    async def designer(agent, text, tools):
        asked.append(text)
        if text.startswith("Design for project"):
            await tools.design_write("home", HOME, "Home")
            await tools.design_write("cart", CART, "Cart")

    # httpx gives up after 5 s by default; a request that starts agent runs can take longer on a loaded machine
    with serve(client.app) as base, httpx.Client(base_url=base, timeout=WAIT_S) as http:
        http.app, f.c = client.app, http
        f.ok(http.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        with client.app.state.flow.conn() as c:
            command_store.accept(c, PID)
        f.sign_discovery()
        f.script.on["designer"] = designer
        f.ok(f.post("/design/start"), 201)
        f.until(lambda: "Design v1: cart" in f.git("log", "--format=%s"), "v1 saved")
        yield f, base, asked


def card(f):
    """A card is open on the latest version, raised as the Approve button does."""
    return f.until(lambda: f.post("/design/approve").json().get("approval"), "design card")["id"]


def test_clickable_and_request_changes_withdraw_the_open_card(app, browser):  # noqa: F811
    f, base, asked = app
    page = browser.new_page()
    old = card(f)
    page.goto(f"{base}/#/p/{PID}/design")
    page.get_by_text("1 link leads nowhere: cart -> payment").wait_for()
    page.get_by_role("button", name="Make it clickable").click()
    dialog = page.get_by_role("dialog")
    assert '<a href="<screen-id>.html">' in dialog.inner_text()
    dialog.get_by_label("Note").fill("Start at home")
    dialog.get_by_role("button", name="Send to designer").click()
    page.get_by_role("button", name="v2", exact=True).wait_for()
    f.until(lambda: any("Make this design clickable" in t and "Start at home" in t for t in asked),
            "the designer got the request")
    assert [a["id"] for a in f.approvals("phase", status="withdrawn")] == [old]
    assert f.get("/design").json()["accepted"] is None and f.approvals("phase") == []
    page.get_by_role("button", name="v1", exact=False).first.click()  # only the latest version can be made clickable
    assert page.get_by_role("button", name="Make it clickable").is_disabled()
    page.get_by_role("button", name="v2", exact=True).click()

    second = card(f)  # v2 can be raised; "Request changes" takes this one away too
    f.ok(f.post("/design/comments", {"screen": "home", "x": 1, "y": 1, "text": "Bigger"}), 201)
    page.get_by_role("button", name="Request changes (1)").click()
    page.get_by_role("dialog").get_by_role("button", name="Send to designer").click()
    page.get_by_role("button", name="v3", exact=True).wait_for()
    assert sorted(a["id"] for a in f.approvals("phase", status="withdrawn")) == sorted([old, second])
    assert f.get("/design").json()["accepted"] is None
    page.close()


def test_a_cut_list_of_dead_links_does_not_claim_to_be_the_whole_count(app, browser):  # noqa: F811
    f, base, _ = app
    service = f.c.app.state.flow
    many = "".join(f"<a href='s{n:02}.html'>go</a>" for n in range(30))
    with service.conn() as c:
        design.write_mockup(c, service.bus, service.project(c, PID), "list", f"<html><body>{many}</body></html>",
                            actor_type="agent", actor_id="designer-1")
    page = browser.new_page()
    page.goto(f"{base}/#/p/{PID}/design")
    page.get_by_text("20 or more links lead nowhere").wait_for()
    assert "(a link needs <screen-id>.html)" in page.inner_text("main.content")
    page.close()


def test_click_through_from_a_screen_to_the_next_and_back(app, browser):  # noqa: F811
    f, base, _ = app
    page = browser.new_page()
    page.goto(f"{base}/#/p/{PID}/design")
    with page.expect_popup() as opened:
        page.locator("figure", has_text="Home").get_by_role("link", name="Click through from here").click()
    tab = opened.value
    tab.get_by_role("link", name="To the cart").click()
    tab.wait_for_url("**/design/v1/cart.html")
    assert tab.title() == "cart screen"
    tab.get_by_role("link", name="Back home").click()
    tab.wait_for_url("**/design/v1/home.html")
    page.close()
