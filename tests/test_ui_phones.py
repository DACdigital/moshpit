"""Signing a phone in, in a real browser: the computer's Phones page on 127.0.0.1, the phone on 127.0.0.2, which the
app sees as an address on the network (tests/two_sided.py).

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from moshpit import commands, db, phones
from moshpit.gates import approvals
from tests.test_ui_next_actor import browser  # noqa: F401  (fixture)
from tests.test_ui_reviews import propose
from tests.two_sided import PHONE_SIDE, TwoSided, phone_socket
from tests.ui_demo import DEMO_ID, seed_demo
from tests.ui_routes import close_page
from tests.ui_server import bound_socket, serve

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
NOT_IN = "This phone is not signed in"


@pytest.fixture
def world(tmp_path, browser):  # noqa: F811
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    path = tmp_path / "m.db"
    seed_demo(path, tmp_path / "repo")
    app, sock = create_app(path, ui_dist=DIST), bound_socket()
    port = sock.getsockname()[1]
    conn, contexts = db.connect(path), []

    def open_page(url, width, **kw):
        ctx = browser.new_context(viewport={"width": width, "height": 844}, **kw)
        contexts.append(ctx)
        page = ctx.new_page()
        page.goto(url)
        return page

    with serve(TwoSided(app), sock=sock, more=(phone_socket(port),)) as computer:
        phone = f"http://{PHONE_SIDE}:{port}"
        phones.save_address(conn, phone)
        try:
            yield SimpleNamespace(path=path, app=app, conn=conn, computer=computer, phone=phone, open=open_page)
        finally:
            for ctx in contexts:
                for page in ctx.pages:
                    close_page(page)
                ctx.close()
            conn.close()


def fits(page):
    return page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def new_link(world):
    computer = world.open(f"{world.computer}/#/phones", 1280)
    computer.get_by_role("button", name="New code").click()
    return computer, computer.get_by_label("Link for the phone").inner_text()


def signed_in(world, path="/"):
    """A phone that has just signed in and shows `path`."""
    page = world.open(new_link(world)[1], 390)
    page.get_by_role("button", name="Sign in this phone").click()
    page.get_by_text("This phone is signed in.").wait_for()
    page.goto(f"{world.phone}/#{path}")
    return page


def test_from_the_qr_code_to_a_signed_in_phone_and_its_end(world):
    computer, link = new_link(world)
    assert link.startswith(f"{world.phone}/#/phone/")
    assert computer.get_by_role("img", name="QR code of the link").evaluate("(i) => i.complete && i.naturalWidth > 0")
    computer.get_by_text("Works once, 4:").wait_for()
    computer.get_by_text("The connection is not encrypted.").wait_for()
    assert world.phone.rsplit(":", 1)[1] in computer.get_by_text("firewall").inner_text()
    computer.get_by_text("No phone is signed in.").wait_for()

    phone = world.open(link, 390)
    name = phone.get_by_label("Name of this phone")
    name.wait_for()
    assert fits(phone) and phone.get_by_text("The connection is not encrypted.").is_visible()
    assert phone.get_by_role("button", name="Sign in this phone").bounding_box()["height"] >= 44
    name.fill("Pocket")
    phone.get_by_role("button", name="Sign in this phone").click()
    phone.get_by_text("This phone is signed in.").wait_for()
    phone.get_by_role("button", name="Kill the amps").wait_for()
    assert "phone/" not in phone.url  # the code left the address bar

    row = computer.get_by_role("listitem").filter(has_text="Pocket")
    row.get_by_text("Ends by itself on").wait_for()
    computer.get_by_text("Pocket is signed in.").wait_for()
    assert computer.get_by_role("img", name="QR code of the link").count() == 0  # it is used up

    phone.reload()
    phone.get_by_role("button", name="Kill the amps").wait_for()
    row.get_by_role("button", name="End").click()
    computer.get_by_text("No phone is signed in.").wait_for()
    phone.reload()
    phone.get_by_role("heading", name=NOT_IN).wait_for()


def test_an_open_page_says_so_when_its_phone_was_ended(world):
    phone = signed_in(world, f"/p/{DEMO_ID}/audit")
    phone.get_by_role("heading", name="Audit").wait_for()
    phones.end_all(world.conn)
    phone.get_by_role("heading", name=NOT_IN).wait_for()


@pytest.mark.parametrize("path", ["/", "/#/phone/not-a-code"])
def test_a_phone_without_a_sign_in_sees_how_to_get_one(world, path):
    phone = world.open(world.phone + path, 390)
    if "phone/" in path:
        phone.get_by_role("button", name="Sign in this phone").click()
        phone.get_by_role("alert").get_by_text("This code was already used, or its 5 minutes are over.").wait_for()
    phone.get_by_role("heading", name=NOT_IN).wait_for()
    assert phone.get_by_role("listitem").all_inner_texts() == [
        "Open moshpit and choose Phones.", "Press New code.", "Point this phone's camera at it."]
    assert "not-a-code" not in phone.url and fits(phone)


def test_a_link_opened_on_the_not_signed_in_page_starts_the_sign_in(world):
    phone = world.open(world.phone, 390)
    phone.get_by_role("heading", name=NOT_IN).wait_for()
    phone.goto(new_link(world)[1])  # the same page, only the part after # changes
    phone.get_by_role("button", name="Sign in this phone").click()
    phone.get_by_text("This phone is signed in.").wait_for()


def test_a_refused_name_keeps_the_form_and_the_code(world):
    phone = world.open(new_link(world)[1], 390)
    phone.get_by_label("Name of this phone").fill("a\u202eb")
    phone.get_by_role("button", name="Sign in this phone").click()
    phone.get_by_role("alert").get_by_text("give the phone a name").wait_for()
    phone.get_by_label("Name of this phone").fill("Pixel")
    phone.get_by_role("button", name="Sign in this phone").click()
    phone.get_by_text("This phone is signed in.").wait_for()


def test_the_name_of_a_phone_is_shown_as_text(world):
    computer, link = new_link(world)
    phone, name = world.open(link, 390), "<img src=x onerror=alert(1)>"
    phone.get_by_label("Name of this phone").fill(name)
    phone.get_by_role("button", name="Sign in this phone").click()
    computer.get_by_text(f"{name} is signed in.").wait_for()
    assert computer.locator(".phone-list .n").inner_text() == name
    assert computer.locator("img[src=x]").count() == 0


def test_a_phone_that_lost_its_write_key_signs_in_again(world):
    phone = signed_in(world)
    phone.evaluate("localStorage.removeItem('moshpit-phone-key')")
    phone.reload()
    phone.get_by_role("heading", name=NOT_IN).wait_for()


def test_the_phone_signs_itself_out(world):
    phone = signed_in(world)
    phone.get_by_role("button", name="More").click()
    phone.get_by_role("button", name="Sign out").click()
    phone.get_by_role("heading", name=NOT_IN).wait_for()
    assert phones.listed(world.conn, 0) == []
    assert phone.evaluate("localStorage.getItem('moshpit-phone-key')") is None


def test_a_phone_decides_gates_and_commands_and_follows_live(world):
    approvals.raise_gate(world.conn, world.app.state.bus, DEMO_ID, "merge", "Merge the opening hours")
    commands.propose(world.conn, DEMO_ID, "setup", "uv sync --frozen", ".moshpit/project.yaml", "c0ffee", "new")
    world.conn.commit()
    phone = signed_in(world, f"/p/{DEMO_ID}/approvals")
    card = phone.locator("article", has_text="Merge the opening hours")
    card.get_by_role("button", name="Reject").click()
    phone.get_by_role("dialog").get_by_role("textbox").fill("not today")
    phone.get_by_role("dialog").get_by_role("button", name="Reject").click()
    phone.locator("article.done", has_text="Merge the opening hours").wait_for()
    approvals.raise_gate(world.conn, world.app.state.bus, DEMO_ID, "merge", "A second gate, raised while the page is open")
    phone.locator("article", has_text="A second gate").wait_for()
    phone.goto(f"{world.phone}/#/p/{DEMO_ID}")
    phone.get_by_role("group", name="Proposed command setup").get_by_role("button", name="Adopt").click()
    phone.get_by_role("group", name="Proposed command setup").wait_for(state="detached")
    assert commands.get(world.conn, DEMO_ID, "setup") == ["uv", "sync", "--frozen"]


def test_a_phone_decides_a_proposal_of_a_review(world):
    phone = signed_in(world, f"/p/{DEMO_ID}/reviews/{propose(world.path)}")
    with phone.expect_response("**/proposals/**") as answer:
        phone.get_by_role("button", name="Reject", exact=True).click()
    assert answer.value.ok
    phone.get_by_text("rejected", exact=True).wait_for()
    assert phone.get_by_text("Only on the computer").count() == 0


def test_the_computer_only_button_is_off_on_a_phone_and_says_why(world):
    phone = signed_in(world, "/new")
    phone.get_by_label("Repo folder (on the moshpit computer)").fill("/home/you/projects/bike-shop")
    assert phone.get_by_role("button", name="Choose folder...").is_disabled()
    phone.get_by_text("Only on the computer that runs moshpit: the button opens a window there. You can type the path here.").wait_for()
    assert fits(phone)
    phone.get_by_role("button", name="More").click()
    assert phone.get_by_role("link", name="Phones").count() == 0


def test_the_phones_page_says_how_to_turn_it_on(world):
    phones.save_address(world.conn, None)
    for width in (390, 1280):
        page = world.open(f"{world.computer}/#/phones", width)
        page.get_by_text("moshpit serve --phone").wait_for()
        assert page.get_by_role("button", name="New code").count() == 0 and fits(page)


def test_end_all_phones(world):
    signed_in(world)
    computer = world.open(f"{world.computer}/#/phones", 390)
    computer.get_by_role("button", name="End all phones").click()
    computer.get_by_text("No phone is signed in.").wait_for()
    assert computer.get_by_role("button", name="End all phones").count() == 0 and fits(computer)


def test_a_code_that_is_over_disappears_and_a_new_one_can_be_made(world):
    computer = world.open("about:blank", 1280)
    computer.clock.install()
    computer.goto(f"{world.computer}/#/phones")
    computer.get_by_role("button", name="New code").click()
    computer.get_by_text("Works once").wait_for()
    first = computer.get_by_label("Link for the phone").inner_text()
    computer.clock.fast_forward(phones.CODE_LIFE * 1000 + 2000)
    computer.get_by_text("This code is over").wait_for()
    assert computer.get_by_role("img", name="QR code of the link").count() == 0
    assert computer.get_by_label("Link for the phone").count() == 0
    with computer.expect_response("**/v1/phones/code") as made:
        computer.get_by_role("button", name="New code").click()
    assert made.value.json()["link"] != first


def test_a_server_that_does_not_answer_is_not_called_a_missing_sign_in(world):
    phone = signed_in(world)
    phone.route("**/v1/phone", lambda route: route.abort())
    phone.reload()
    again = phone.get_by_role("button", name="Try again")
    again.wait_for()
    assert phone.get_by_role("heading", name=NOT_IN).count() == 0
    phone.unroute("**/v1/phone")
    again.click()
    phone.get_by_role("button", name="Kill the amps").wait_for()


def test_the_github_look_is_on_for_a_phone(world):
    page = world.open(new_link(world)[1], 390)
    page.get_by_role("button", name="Sign in this phone").click()
    page.get_by_text("This phone is signed in.").wait_for()

    def answer(route):
        r = route.fetch()
        route.fulfill(response=r, json=r.json() | {"github_main": {"ahead": 2, "looked": True}})
    page.route("**/next", answer)
    page.goto(f"{world.phone}/#/p/{DEMO_ID}")
    look = page.get_by_role("button", name="Look at GitHub now")
    look.wait_for()
    assert look.is_enabled()
    with page.expect_response("**/github-main/look") as looked:
        look.click()
    assert looked.value.status not in (401, 403)
