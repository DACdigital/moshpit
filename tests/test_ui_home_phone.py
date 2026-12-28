"""A project's home opened by another address than a loopback one, as a phone on the home network opens it: the
commands are not for it, so it shows no error about them, and only says that one waits for the computer. A real server
on 127.0.0.2, which moshpit does not count as loopback, and a browser. Skipped when playwright, a browser or ui/dist is
missing (CI builds the UI and installs chromium)."""

import socket

import pytest

from tests.test_ui_command_review import DIST, change, something_happened
from tests.test_ui_resume import DESKTOP, PHONE, browser  # noqa: F401  (browser is a fixture)
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page
from tests.ui_server import serve

NOTE = "must be accepted on the computer moshpit runs on"
HOSTS = ("sandbox_hosts", '["secret.example.org"]')  # it blocks no work, so no other card names it
VIEWS = pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    """(address from the home network, database, app)."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("home-phone")
    path = tmp / "m.db"
    seed_demo(path, tmp / "repo")
    app = create_app(path, ui_dist=DIST)
    sock = socket.socket()
    sock.bind(("127.0.0.2", 0))
    port = sock.getsockname()[1]
    with serve(app, sock=sock):
        yield f"http://127.0.0.2:{port}", path, app


def open_home(browser, server, viewport):  # noqa: F811
    """The page, once it has the answer about the commands."""
    page = browser.new_page(viewport=viewport)
    with page.expect_response("**/commands") as answer:
        page.goto(f"{server[0]}/#/p/{DEMO_ID}")
    assert answer.value.status == 403  # the commands stay closed to this address
    answer.value.finished()
    page.get_by_role("region", name="Your move").wait_for()
    page.get_by_role("heading", name="The crew").wait_for()
    return page


@VIEWS
def test_with_nothing_waiting_there_is_no_box_about_commands(browser, server, viewport, tmp_path):  # noqa: F811
    change(server[1])
    page = open_home(browser, server, viewport)
    try:
        assert page.get_by_text("Could not load the commands").count() == 0
        assert page.get_by_text("loopback").count() == 0
        assert page.get_by_role("region", name="Commands to review").count() == 0
        page.screenshot(path=tmp_path / "home-nothing.png", full_page=True)
    finally:
        close_page(page)


@VIEWS
def test_a_waiting_command_is_to_be_accepted_on_the_computer(browser, server, viewport, tmp_path):  # noqa: F811
    change(server[1], propose=[HOSTS])
    page = open_home(browser, server, viewport)
    try:
        card = page.get_by_role("region", name="Commands to review")
        card.get_by_text(NOTE).wait_for()
        assert card.get_by_role("button").count() == 0
        assert "secret.example.org" not in page.content()  # only that one waits
        assert page.get_by_text("Could not load the commands").count() == 0
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.screenshot(path=tmp_path / "home-waiting.png", full_page=True)
        change(server[1])  # accepted or taken back on the computer
        something_happened(server)
        card.wait_for(state="detached")
    finally:
        close_page(page)


def test_a_card_that_names_the_command_has_no_button_to_show_it(browser, server):  # noqa: F811
    change(server[1], propose=[("seat_owner", '"pat"')])  # agents wait for it, so the move card says so
    page = open_home(browser, server, PHONE)
    try:
        move = page.get_by_role("region", name="Your move")
        move.get_by_text("accept the seat owner").wait_for()
        page.get_by_text(NOTE).wait_for()
        assert page.get_by_role("button", name="Show the command").count() == 0
    finally:
        close_page(page)


def test_another_failure_to_load_the_commands_is_still_said(browser, server):  # noqa: F811
    change(server[1])
    page = browser.new_page()
    try:
        page.route("**/commands", lambda r: r.fulfill(status=500, json={"error": {"code": "BOOM", "message": "it broke"}}))
        page.goto(f"{server[0]}/#/p/{DEMO_ID}")
        page.get_by_text("Could not load the commands to review. it broke").wait_for()
    finally:
        close_page(page)


def test_an_address_from_the_home_network_learns_only_that_a_command_waits(server):
    """Plain requests, as another program on the network could send them."""
    import httpx

    url = f"{server[0]}/v1/projects/{DEMO_ID}"
    with httpx.Client(trust_env=False) as client:
        change(server[1])
        quiet = client.get(f"{url}/next").json()
        change(server[1], propose=[HOSTS])
        refused = client.get(f"{url}/commands")
        answer = client.get(f"{url}/next")
    assert refused.status_code == 403 and "secret.example.org" not in refused.text
    assert (quiet["command_waits"], answer.json()["command_waits"]) == (False, True)
    assert "secret.example.org" not in answer.text
    assert answer.json() == quiet | {"command_waits": True}
