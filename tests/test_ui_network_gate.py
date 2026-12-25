"""A gate for a network request in a real browser: it names the host and cannot be remembered for later runs.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import pytest

from moshpit import db
from moshpit.events import EventBus
from moshpit.gates import approvals
from tests.test_ui_questions import browser, serve  # noqa: F401
from tests.ui_demo import DEMO_ID
from tests.ui_routes import close_page


@pytest.mark.parametrize("width", [390, 1280], ids=["phone", "desktop"])
def test_a_network_gate_names_the_host_and_offers_no_remember(browser, serve, width, tmp_path):  # noqa: F811
    base_url, path, _ = serve([])
    conn = db.connect(path)
    for action in ("SandboxNetworkAccess(example.org)", "Bash(npm install left-pad)"):
        approvals.raise_gate(conn, EventBus(), DEMO_ID, "risky", f"Allow {action}", role="backend-dev", action=action)
    conn.close()
    page = browser.new_page(viewport={"width": width, "height": 900})
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/approvals")
        network = page.get_by_role("article").filter(has_text="Allow SandboxNetworkAccess(example.org)")
        network.get_by_role("button", name="Approve").wait_for()
        # the control: a command gate on the same screen still offers it
        assert page.get_by_role("article").filter(has_text="npm install left-pad").get_by_role("checkbox").count() == 1
        assert network.get_by_role("checkbox").count() == 0
        network.screenshot(path=str(tmp_path / f"network-gate-{width}.png"))
    finally:
        close_page(page)
