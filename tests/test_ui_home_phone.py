"""A project's home on a signed-in phone: the commands of the repository are shown and accepted there as on the computer.
A phone that is not signed in learns nothing about them. Skipped when playwright, a browser or ui/dist is missing (CI
builds the UI and installs chromium)."""

import httpx

from moshpit import commands
from tests.test_ui_command_review import change
from tests.test_ui_phones import browser, fits, signed_in, world  # noqa: F401  (browser and world are fixtures)
from tests.ui_demo import DEMO_ID

HOSTS = ("sandbox_hosts", '["secret.example.org"]')
OWNER = ("seat_owner", '"pat"')  # agents wait for it, so the move card names it
HOME = f"/p/{DEMO_ID}"


def open_home(world):  # noqa: F811
    """The page, once it has the answer about the commands."""
    page = signed_in(world)
    with page.expect_response("**/commands") as answer:
        page.goto(f"{world.phone}/#{HOME}")
    assert answer.value.ok
    page.get_by_role("region", name="Your move").wait_for()
    page.get_by_role("heading", name="The crew").wait_for()
    return page


def test_with_nothing_accepted_the_field_to_type_a_test_command_stands_alone(world):  # noqa: F811
    change(world.path)
    page = open_home(world)
    card = page.get_by_role("region", name="Commands to review")
    card.wait_for()
    group = card.get_by_role("group", name="Type a test command")
    group.wait_for()
    assert group.get_by_text("No test command is accepted yet").is_visible()
    assert group.get_by_text("nothing runs until you accept it").is_visible()
    assert group.get_by_role("button", name="Adopt test command").is_disabled()
    assert fits(page)
    assert page.get_by_text("Could not load the commands").count() == 0


def test_a_waiting_setting_is_read_and_accepted_on_the_phone(world):  # noqa: F811
    change(world.path, propose=[HOSTS])
    page = open_home(world)
    card = page.get_by_role("group", name="Proposed setting allowed hosts")
    card.get_by_text("secret.example.org").first.wait_for()
    assert fits(page)
    card.get_by_role("button", name="Adopt").click()
    card.wait_for(state="detached")
    assert commands.pending(world.conn, DEMO_ID) == []


def test_the_move_card_leads_to_the_setting_agents_wait_for(world):  # noqa: F811
    change(world.path, propose=[OWNER])
    page = open_home(world)
    page.get_by_role("button", name="Show the command").click()
    page.get_by_role("group", name="Proposed setting seat owner").wait_for()


def test_a_phone_that_is_not_signed_in_learns_nothing_about_a_waiting_command(world):  # noqa: F811
    change(world.path, propose=[HOSTS])
    with httpx.Client(trust_env=False) as client:
        answers = [client.get(f"{world.phone}/v1/projects/{DEMO_ID}/{path}") for path in ("commands", "next")]
    assert [a.status_code for a in answers] == [401, 401]
    assert not any("secret.example.org" in a.text or "command" in a.text for a in answers)
