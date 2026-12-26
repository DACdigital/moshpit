"""Kill the amps in the browser: with one live run, one queued run and a lead restart waiting out its backoff, the
button leaves nothing to start, and the project says it is stopped until a person starts the lead. A real server, fake
SDK. Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import asyncio
import re
import threading

import pytest

from moshpit import audit, db
from moshpit.gates import approvals
from moshpit.runs import manager
from moshpit.workers.base import AuthStatus
from tests.fakes import init_msg
from tests.run_env import Env
from tests.test_stop_dead_runs import dead_run
from tests.test_ui_resume import DIST, browser  # noqa: F401  (browser is a fixture)
from tests.ui_routes import close_page
from tests.ui_server import serve
from tests.waiting import until

BACKOFF_S = 3.0  # the restart waits this long after the lead fails before it checks for a stop
STOPPED = "Nothing starts until you start the lead."


@pytest.fixture
def server(tmp_path, repo, monkeypatch, short_stop_grace):  # the fake worker ignores the interrupt: with the real
    # wait, stopping the app takes longer than serve() waits, and the server outlives the test
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    from moshpit.api import create_app

    e = Env(tmp_path, repo, monkeypatch)
    crash = threading.Event()  # set: the lead run fails
    logged_out = threading.Event()  # set: the seat login check fails

    async def check(seat):
        return AuthStatus(False, None, "not logged in") if logged_out.is_set() else AuthStatus(True, "ok")

    async def behavior(client, text):
        yield init_msg()
        if text.startswith("You are the lead agent"):
            while not crash.is_set():
                await asyncio.sleep(0.02)
            raise RuntimeError("boom")
        await asyncio.Event().wait()

    e.sdk.behavior = behavior
    app = create_app(e.db_path, lead_auto=True, ui_dist=DIST)
    e.mgr.adapter.check = check
    app.state.runs.adapter, app.state.runs.auth_check = e.mgr.adapter, True  # no real Claude behind the app
    app.state.lead.restart_base_s = BACKOFF_S
    with serve(app) as base:
        yield base, e, crash, logged_out
        crash.set()
    e.close()


def test_kill_the_amps_leaves_nothing_to_start(browser, server, tmp_path):  # noqa: F811
    base, e, crash, logged_out = server
    one, two = e.task("one"), e.task("two")
    e.conn.execute("UPDATE project SET current_phase = 'build' WHERE id = 'demo'")  # the home screen lists tasks
    e.conn.commit()
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    banner = page.locator("[role=status].note", has_text=STOPPED)  # the project line, not the message on a save

    def statuses() -> list[str]:
        return sorted(r["status"] for r in page.request.get(f"{base}/v1/projects/demo/runs").json()["items"])

    def audited() -> bool:
        conn = db.connect(e.db_path)
        try:
            return bool(conn.execute("SELECT 1 FROM audit_event WHERE action = 'did not restart lead'").fetchone())
        finally:
            conn.close()

    def lead_failed() -> bool:
        conn = db.connect(e.db_path)
        try:
            return bool(conn.execute("SELECT 1 FROM run WHERE project_id = 'demo' AND status = 'failed'").fetchone())
        finally:
            conn.close()

    def limit(n: int) -> None:
        e.conn.execute("UPDATE project SET max_parallel_agents = ? WHERE id = 'demo'", (n,))
        e.conn.commit()

    try:
        limit(2)
        assert page.request.post(f"{base}/v1/projects/demo/lead").status == 201
        for agent, task in (("A-05", one), ("A-06", two)):
            assert page.request.post(f"{base}/v1/projects/demo/runs", data={"agent_id": agent, "task_id": task}).ok
        limit(1)  # the crashed lead frees no slot: the second run stays queued
        until(lambda: statuses() == ["queued", "running", "running"], "a live lead, a live run and a queued run",
              observe=statuses)
        page.goto(f"{base}/#/p/demo")  # load the page and open the confirmation before the crash: the restart's
        page.get_by_role("button", name="Kill the amps").click()  # backoff must not pay for the slow UI work
        crash.set()  # from here the clock runs: confirm the lead failed, then press the button
        until(lead_failed, "the lead failed and the restart waits out its backoff")
        page.get_by_role("button", name="Stop all runs").click()
        banner.wait_for()
        page.screenshot(path=str(tmp_path / "stopped.png"))
        stopped = ["failed", "interrupted"]  # the lead crashed, the worker was stopped, the queued run is gone
        until(lambda: statuses() == stopped, "the live run ended", observe=statuses)
        until(audited, "the lead restart gave up after its backoff", wait_s=BACKOFF_S + 10)
        assert statuses() == stopped  # nothing new came after the backoff
        assert [r["status"] for r in e.q("SELECT status FROM agent WHERE project_id = 'demo' AND id = 'A-05'")] == ["stopped"]
        page.screenshot(path=str(tmp_path / "after-backoff.png"))
        page.reload()
        banner.wait_for()
        page.screenshot(path=str(tmp_path / "reloaded.png"))
        rows = e.q("SELECT status FROM task WHERE id IN (?, ?)", one, two)
        assert [r["status"] for r in rows] == ["stuck", "stuck"]  # both set aside: the live one and the queued one
        why = page.locator("span.plain", has_text=re.compile(r"stuck, Stopped by you at \d\d:\d\d")).first
        why.scroll_into_view_if_needed()
        page.screenshot(path=str(tmp_path / "set-aside.png"))
        page.set_viewport_size({"width": 390, "height": 844})  # the line shows on a phone too
        page.reload()
        banner.wait_for()
        page.screenshot(path=str(tmp_path / "phone.png"))
        page.set_viewport_size({"width": 1440, "height": 900})
        approvals.raise_gate(e.conn, e.bus, "demo", "risky", "Allow Bash(npm publish)", agent_id="A-05",
                             role="backend-dev", action="Bash(npm publish)")
        page.goto(f"{base}/#/p/demo/approvals")
        page.get_by_role("button", name="Approve").click()
        page.get_by_text("Saved. Stopped by you").wait_for()
        page.goto(f"{base}/#/")  # All projects says it too
        page.locator(".pcard .note", has_text=STOPPED).wait_for()
        page.screenshot(path=str(tmp_path / "all-projects.png"))
        crash.clear()  # the lead started now stays up
        start = page.get_by_role("button", name="Start the lead")
        page.goto(f"{base}/#/p/demo")
        logged_out.set()  # a start that fails says why, and the stop stays
        start.click()
        page.get_by_text("The lead did not start: seat login failed: not logged in").wait_for()
        banner.wait_for()
        page.screenshot(path=str(tmp_path / "login-failed.png"))
        logged_out.clear()
        for name, size in (("desktop", {"width": 1440, "height": 900}), ("phone", {"width": 390, "height": 844})):
            if name == "phone":  # stop again, then the same at phone width
                page.get_by_role("button", name="Kill the amps").click()
                page.get_by_role("button", name="Stop all runs").click()
                banner.wait_for()
                until(lambda: "running" not in statuses(), "the lead ended", observe=statuses)
                page.set_viewport_size(size)
                page.reload()
            banner.wait_for()
            page.screenshot(path=str(tmp_path / f"{name}-before-button.png"))
            start.click()
            banner.wait_for(state="detached")
            until(lambda: statuses().count("running") == 1, "the lead runs", observe=statuses)
            page.screenshot(path=str(tmp_path / f"{name}-after-button.png"))
    finally:
        close_page(page)


def test_a_stopped_worker_is_started_again_from_its_run_page(browser, server, tmp_path):  # noqa: F811
    base, e, _, _ = server
    tid = e.task("one")
    page = browser.new_page(viewport={"width": 1440, "height": 900})

    def runs() -> list[tuple[str, str]]:
        items = page.request.get(f"{base}/v1/projects/demo/runs").json()["items"]
        return sorted((r["id"], r["status"]) for r in items)

    try:
        first = page.request.post(f"{base}/v1/projects/demo/runs", data={"agent_id": "A-05", "task_id": tid}).json()["id"]
        until(lambda: runs() == [(first, "running")], "the worker runs", observe=runs)
        page.goto(f"{base}/#/p/demo/runs/{first}")
        page.get_by_role("button", name="Stop", exact=True).click()
        page.get_by_role("button", name="Stop run").click()
        resume = page.get_by_role("button", name="Resume run")
        resume.wait_for()
        assert runs() == [(first, "interrupted")]  # the run end started nothing by itself
        page.screenshot(path=str(tmp_path / "worker-stopped-desktop.png"))
        page.set_viewport_size({"width": 390, "height": 844})
        page.reload()
        resume.scroll_into_view_if_needed()
        page.screenshot(path=str(tmp_path / "worker-stopped-phone.png"))
        resume.click()
        until(lambda: [s for _, s in runs()] == ["interrupted", "running"], "the worker runs again", observe=runs)
        page.get_by_role("heading", name=re.compile(f"Run (?!{re.escape(first)}$)A-05")).wait_for()
        page.screenshot(path=str(tmp_path / "worker-resumed-phone.png"))
    finally:
        close_page(page)


def test_the_run_page_says_a_stop_of_a_starting_run_was_taken(browser, server, tmp_path):  # noqa: F811
    base, e, _, _ = server
    tid = e.task("one")
    up, gate = threading.Event(), threading.Event()
    real_start = e.mgr.adapter.start

    async def slow_start(spec):  # the process is not up until the test lets it
        up.set()
        while not gate.is_set():
            await asyncio.sleep(0.02)
        return await real_start(spec)

    e.mgr.adapter.start = slow_start
    page = browser.new_page(viewport={"width": 1440, "height": 900})

    def statuses() -> list[str]:
        return [r["status"] for r in page.request.get(f"{base}/v1/projects/demo/runs").json()["items"]]

    try:
        page.goto(f"{base}/#/p/demo")
        page.evaluate("body => { fetch('/v1/projects/demo/runs', {method: 'POST', body,"  # answers only once it is up
                      " headers: {'Content-Type': 'application/json'}}) }", f'{{"agent_id": "A-05", "task_id": "{tid}"}}')
        until(up.is_set, "the start is under way")
        page.goto(f"{base}/#/p/demo/runs/A-05.1")
        note = page.get_by_text("Stop taken. The run is ending.")
        page.route("**/runs/A-05.1/stop", lambda route: route.fulfill(status=500, body="no"))
        page.get_by_role("button", name="Stop", exact=True).click()
        with page.expect_response("**/runs/A-05.1/stop"):
            page.get_by_role("button", name="Stop run").click()
        page.locator(".card", has=page.get_by_label("Message to the agent")).get_by_role("alert").wait_for()
        assert note.count() == 0  # a refused stop was not taken
        page.unroute("**/runs/A-05.1/stop")
        page.get_by_role("button", name="Stop", exact=True).click()
        page.get_by_role("button", name="Stop run").click()
        note.wait_for()
        page.set_viewport_size({"width": 390, "height": 844})
        note.scroll_into_view_if_needed()
        page.screenshot(path=str(tmp_path / "stop-taken-phone.png"))
        page.set_viewport_size({"width": 1440, "height": 900})
        page.screenshot(path=str(tmp_path / "stop-taken.png"))
        gate.set()
        page.get_by_role("button", name="Resume run").wait_for()
        note.wait_for(state="detached")  # the run has ended: nothing is still ending
        assert statuses() == ["interrupted"]
        page.get_by_role("button", name="Resume run").click()
        page.get_by_role("heading", name=re.compile(r"Run (?!A-05\.1$)A-05")).wait_for()
        page.get_by_role("button", name="Interrupt").and_(page.locator(":enabled")).wait_for()
        assert note.count() == 0  # the note belongs to the stopped run, not to the one that goes on from it
    finally:
        gate.set()
        close_page(page)


def test_a_run_with_no_process_shows_as_stale_and_can_be_stopped(browser, server, tmp_path):  # noqa: F811
    base, e, _, _ = server
    e.conn.execute("UPDATE agent SET status = 'running' WHERE project_id = 'demo' AND id = 'A-05'")
    dead_run(e, "demo", "A-05.1", "A-05")
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    try:
        page.goto(f"{base}/#/p/demo/crew")
        card = page.locator(".card.m", has_text="A-05")
        card.get_by_text("No process is behind its run.").wait_for()
        assert card.get_by_text("stale", exact=True).count() == 1
        page.screenshot(path=str(tmp_path / "stale-crew.png"))
        page.goto(f"{base}/#/p/demo/runs")
        page.locator("span.pill.warn", has_text="stale").wait_for()
        page.goto(f"{base}/#/p/demo/runs/A-05.1")
        page.get_by_text("No process is behind this run. Stop ends it.").wait_for()
        assert page.get_by_role("button", name="Interrupt").is_disabled()
        page.screenshot(path=str(tmp_path / "stale-run.png"))
        page.get_by_role("button", name="Stop", exact=True).click()
        page.get_by_role("button", name="Stop run").click()
        page.get_by_role("button", name="Resume run").wait_for()
        assert e.run("A-05.1")["status"] == "interrupted"
    finally:
        close_page(page)


@pytest.mark.parametrize("size", [(1440, 900), (390, 844)], ids=["desktop", "phone"])
def test_a_silent_run_says_since_when_and_keeps_its_controls(browser, server, tmp_path, monkeypatch, size):  # noqa: F811
    base, e, _, _ = server
    tid = e.task("one")
    page = browser.new_page(viewport={"width": size[0], "height": size[1]})
    try:
        page.request.post(f"{base}/v1/projects/demo/runs", data={"agent_id": "A-05", "task_id": tid})
        until(lambda: e.run("A-05.1")["status"] == "running", "the worker runs")
        monkeypatch.setattr(manager, "SILENT_SHOW_S", 0)  # as if 15 minutes had passed with nothing from the run
        page.goto(f"{base}/#/p/demo/crew")
        card = page.locator(".card.m", has_text="A-05")
        card.get_by_text(re.compile(r"^running, no sign of life since \d\d:\d\d$")).wait_for()
        card.scroll_into_view_if_needed()
        page.screenshot(path=str(tmp_path / "silent-crew.png"))
        page.goto(f"{base}/#/p/demo/runs")
        page.get_by_text(re.compile("^no sign of life since ")).wait_for()
        page.goto(f"{base}/#/p/demo/runs/A-05.1")
        page.get_by_label(re.compile("^running, no sign of life since ")).wait_for()
        page.get_by_text("moshpit stops the run after 30 minutes without one").wait_for()
        assert page.get_by_role("button", name="Interrupt").is_enabled()
        page.screenshot(path=str(tmp_path / "silent-run.png"))
    finally:
        close_page(page)


@pytest.mark.parametrize("size", [(1440, 900), (390, 844)], ids=["desktop", "phone"])
def test_the_home_page_says_that_a_silent_lead_was_given_up(browser, server, tmp_path, size):  # noqa: F811
    base, e, _, _ = server
    e.conn.execute("INSERT INTO run (project_id, id, uid, agent_id, mode, status, started_at, ended_at, created_at)"
                   " VALUES ('demo', 'A-01.1', 'u-lead', 'A-01', 'build', 'failed', ?, ?, ?)", (db.now(),) * 3)
    audit.record(e.conn, "demo", "gave up restarting lead", "run", "A-01.1", {"reason": "silent", "restarts": 3},
                 actor_type="moshpit", actor_id="moshpit")
    e.conn.commit()
    page = browser.new_page(viewport={"width": size[0], "height": size[1]})
    try:
        page.goto(f"{base}/#/p/demo")
        page.get_by_text("The lead stopped: it showed no sign of life").wait_for()
        assert page.get_by_role("button", name="Start the lead").is_enabled()
        page.screenshot(path=str(tmp_path / "lead-given-up.png"))
    finally:
        close_page(page)


def test_stop_on_the_page_of_a_queued_run_takes_it_out_of_the_queue(browser, server, tmp_path):  # noqa: F811
    base, e, _, _ = server
    one, two = e.task("one"), e.task("two")
    e.conn.execute("UPDATE project SET max_parallel_agents = 1 WHERE id = 'demo'")  # the second run waits
    e.conn.commit()
    page = browser.new_page(viewport={"width": 390, "height": 844})

    def listed() -> dict:
        return {r["id"]: r["state"] for r in page.request.get(f"{base}/v1/projects/demo/runs").json()["items"]}

    try:
        for agent, tid in (("A-05", one), ("A-06", two)):
            page.request.post(f"{base}/v1/projects/demo/runs", data={"agent_id": agent, "task_id": tid})
        assert listed()["A-06.1"] == "queued"
        page.goto(f"{base}/#/p/demo/runs/A-06.1")
        page.get_by_role("button", name="Stop", exact=True).click()
        page.get_by_role("button", name="Stop run").click()
        page.get_by_text("Stop taken. Run A-06.1 left the queue.").wait_for()
        assert "A-06.1" not in listed()
    finally:
        close_page(page)
