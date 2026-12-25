"""The Outcomes screens say why the scenarios of an item are not being written. Skipped without playwright, a browser or
ui/dist."""

import socket
import threading

import pytest

from moshpit import audit, db
from moshpit.flow import acceptance
from tests.test_ui_mobile import DIST, PHONE, browser, open_page  # noqa: F401  (browser is a fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.waiting import until


@pytest.fixture(scope="module")
def base_url(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("outcomes")
    seed_demo(tmp / "o.db", tmp / "repo")
    conn = db.connect(tmp / "o.db")
    try:
        acceptance.claim(conn, DEMO_ID, "R-1")  # writing
        audit.record(conn, DEMO_ID, "scenarios not started", "scenarios", "R-1",
                     {"code": "UNKNOWN_MCP_SERVER", "gave_up": True}, actor_type="moshpit", actor_id="moshpit")
        conn.commit()
    finally:
        conn.close()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(tmp / "o.db", ui_dist=DIST), host="127.0.0.1", port=port,
                                           log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    until(lambda: server.started, "the test server started", observe=lambda: f"started={server.started}")
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    t.join(timeout=5)


@pytest.mark.parametrize("path", ["outcomes", "outcomes/R-1"])
def test_the_item_says_why_its_scenarios_are_not_written(browser, base_url, path):
    ctx, page = open_page(browser, base_url, f"/p/{DEMO_ID}/{path}", PHONE)
    try:
        shown = page.locator("main.content").inner_text()
        why = "could not be started (UNKNOWN_MCP_SERVER)"
        assert why in shown  # the row shows the warning too, minus the wording of the button it does not have
        assert "is writing" not in shown  # nobody is writing them
        assert ("not written yet" in shown) == ("/" in path)  # the item page keeps the status sentence; the row shows the warning instead
    finally:
        ctx.close()


def test_try_again_is_on_the_item(browser, base_url):
    ctx, page = open_page(browser, base_url, f"/p/{DEMO_ID}/outcomes/R-1", PHONE)
    try:
        button = page.get_by_role("button", name="Try again")
        assert button.is_visible() and button.bounding_box()["height"] >= 40
    finally:
        ctx.close()
