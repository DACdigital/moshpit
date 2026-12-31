"""The home pages never call it "Your move" to send a ready task that moshpit sends by itself. A real server with its
dispatcher and a browser, fake SDK. Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and
installs chromium)."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from tests.command_store import set_command
from tests.fakes import init_msg
from tests.run_env import Env
from tests.test_ui_resume import DESKTOP, DIST, PHONE, browser  # noqa: F401  (browser is a fixture)
from tests.test_ui_start_planning import move, open_home
from tests.ui_routes import close_page
from tests.ui_server import serve
from tests.waiting import WAIT_S

VIEWS = pytest.mark.parametrize("viewport", [DESKTOP, PHONE], ids=["desktop", "phone"])


@pytest.fixture
def sends(tmp_path, repo, monkeypatch):
    """The server's address, its environment and its app, with the dispatcher on as `moshpit serve` has it. With no
    tick and no event it starts nothing by itself, so what the pages say before a start stays on screen; a test asks
    for a pass when it needs one."""
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    e = Env(tmp_path, repo, monkeypatch)
    set_command(e.conn, "test", "true")
    e.conn.execute("UPDATE project SET current_phase = 'build' WHERE id = 'demo'")
    e.conn.commit()

    async def behavior(client, text):
        yield init_msg()
        await client._gate.wait()  # an agent that started stays at work until it is stopped

    e.sdk.behavior = behavior
    app = create_app(e.db_path, ui_dist=DIST, dispatch_auto=True)
    app.state.runs.adapter, app.state.runs.auth_check = e.mgr.adapter, True  # no real Claude behind the app
    app.state.flow.dispatcher.tick_s = 0
    with serve(app) as base:
        yield base, e, app
        with httpx.Client(base_url=f"{base}/v1/projects/demo", trust_env=False) as client:
            for run in e.q("SELECT id FROM run WHERE project_id = 'demo' AND status = 'running'"):
                client.post(f"/runs/{run['id']}/stop", timeout=WAIT_S)  # or it would keep the server from stopping
    e.close()


def run_pass(browser, base):  # noqa: F811
    page = browser.new_page()
    try:
        answer = page.request.post(f"{base}/v1/projects/demo/build/dispatcher/pass")
        assert answer.ok, answer.text()
        return answer.json()
    finally:
        close_page(page)


def autonomy(e, value):
    e.conn.execute("UPDATE project SET autonomy = ? WHERE id = 'demo'", (value,))
    e.conn.commit()


@VIEWS
@pytest.mark.parametrize("mode", ["autonomous", "supervised"])
def test_a_ready_task_that_moshpit_sends_is_not_your_move(browser, sends, mode, viewport, tmp_path):  # noqa: F811
    base, e, app = sends
    autonomy(e, mode)
    e.task()
    page = open_home(browser, base, viewport)
    try:
        move(page).get_by_role("heading", name="moshpit sends 1 ready task to the crew").wait_for()
        assert "Your move" not in move(page).inner_text()
        assert move(page).get_by_role("button", name="Send").count() == 0
        page.screenshot(path=tmp_path / "home.png", full_page=True)
        page.goto(f"{base}/#/")
        card = page.get_by_role("article").filter(has_text="Demo")
        card.get_by_text("moshpit sends 1 ready task to the crew").wait_for()
        assert card.get_by_text("Your move").count() == 0
        assert card.get_by_text("The band is playing").is_visible()
    finally:
        close_page(page)


def wip(e, app):
    e.conn.execute("UPDATE project SET max_parallel_agents = 1 WHERE id = 'demo'")


def agent(e, app):
    """One builder of the role: the second task waits for it."""
    e.conn.execute("UPDATE agent SET def_status = 'disabled' WHERE project_id = 'demo' AND role_id = 'backend-dev'"
                   " AND id != (SELECT MIN(id) FROM agent WHERE project_id = 'demo' AND role_id = 'backend-dev')")


def files(e, app):
    e.conn.execute("""UPDATE task SET owns = '["add.py"]' WHERE project_id = 'demo'""")


@pytest.mark.parametrize("limit", [wip, agent, files])
def test_a_ready_task_that_waits_for_a_running_one_is_not_your_move(browser, sends, limit):  # noqa: F811
    base, e, app = sends
    e.task("First")
    e.task("Second")
    limit(e, app)
    e.conn.commit()
    assert len(run_pass(browser, base)["started"]) == 1
    page = open_home(browser, base)
    try:
        move(page).get_by_role("heading", name="Nothing for you. 1 agent is on it.").wait_for()
    finally:
        close_page(page)


def seat_paused(e, app):
    app.state.runs.seats["default"] = {"windows": {}, "paused_until": 4_000_000_000}


def queue_point(e, app):
    e.conn.execute("UPDATE project SET queue_at = 0 WHERE id = 'demo'")


@pytest.mark.parametrize("limit, why", [(seat_paused, "seat default is paused"),
                                        (queue_point, "seat default at its queue point (0%)")])
def test_a_ready_task_that_waits_for_the_seat_is_not_your_move(browser, sends, limit, why):  # noqa: F811
    base, e, app = sends
    e.task()
    limit(e, app)
    e.conn.commit()
    page = open_home(browser, base)
    try:
        move(page).get_by_role("heading", name="moshpit sends 1 ready task to the crew").wait_for()
        move(page).get_by_text(why).wait_for()
    finally:
        close_page(page)


def test_a_paused_dispatcher_leaves_the_send_to_you(browser, sends):  # noqa: F811
    base, e, app = sends
    e.task()
    app.state.flow.dispatcher.pause("demo", "pat", "lunch")
    page = open_home(browser, base)
    try:
        move(page).get_by_role("heading", name="Send 1 ready task to the crew").wait_for()
    finally:
        close_page(page)


def test_a_refused_start_leaves_the_send_to_you_until_a_start_works(browser, sends):  # noqa: F811
    base, e, app = sends
    set_command(e.conn, "setup", "false")  # the new worktree cannot be set up, so the start is refused
    tid = e.task()
    assert run_pass(browser, base)["waiting"][0]["reason"].startswith("start refused")
    page = open_home(browser, base)
    try:
        move(page).get_by_role("heading", name="Send 1 ready task to the crew").wait_for()
        set_command(e.conn, "setup", "true")
        assert len(run_pass(browser, base)["started"]) == 1
        e.conn.execute("UPDATE task SET status = 'ready' WHERE project_id = 'demo' AND id = ?", (tid,))
        app.state.runs.seats["default"] = {"windows": {}, "paused_until": 4_000_000_000}  # no new start yet
        e.conn.commit()
        page.reload()
        move(page).get_by_role("heading", name="Nothing for you. 1 agent is on it.").wait_for()
    finally:
        close_page(page)


@pytest.mark.parametrize("viewport", [PHONE, {"width": 1280, "height": 800}], ids=["phone", "wide"])
def test_the_limit_card_shows_the_reset_on_home(browser, sends, viewport, tmp_path):  # noqa: F811
    base, e, app = sends
    reset = (datetime.now(UTC) + timedelta(hours=30)).timestamp()  # a real instant: the card's clock is the real one
    app.state.runs.seats["default"] = {"windows": {"five_hour": {"utilization": 0.99, "resets_at": reset}}}
    page = browser.new_page()
    try:
        answer = page.request.post(f"{base}/v1/projects/demo/planning/start")
        assert answer.status == 201, answer.text()
    finally:
        close_page(page)
    assert app.state.runs.queued(), "the planner waits for the limit, it does not start"
    home = open_home(browser, base, viewport)
    try:
        move(home).get_by_role("heading", name="Waiting for the usage limit", exact=True).wait_for()
        move(home).get_by_text("Goes on by itself on").wait_for()
        move(home).get_by_text("On a break").wait_for()  # the small line above the heading: nothing runs, the project waits
        assert move(home).get_by_text("The band is playing").count() == 0
        home.screenshot(path=tmp_path / f"limit-{viewport['width']}.png", full_page=True)
        home.goto(f"{base}/#/")
        card = home.get_by_role("article").filter(has_text="Demo")
        card.get_by_text("On a break").wait_for()  # the overview card carries the same line for the same state
        assert card.get_by_text("The band is playing").count() == 0
    finally:
        close_page(home)
