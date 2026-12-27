"""A mockup opened from the UI route in a real browser is a still page: no script of the file runs, and the links
between screens work.

The browser cases are skipped when playwright or a browser is missing."""

import pytest
from fastapi.testclient import TestClient

from moshpit.api import create_app
from tests.test_ui_mobile import browser  # noqa: F401  (the browser fixture)
from tests.ui_server import serve

# Written straight to the folder, as a change made without the design tool would be: the save check refuses all of it.
SCRIPTED = ("<html><head><title>still</title><script>document.title = 'RAN'</script></head><body>"
            "<img src='data:,' onerror=\"document.title = 'RAN'\"><a href='next.html'>Next</a></body></html>")
NEXT = "<html><head><title>next</title></head><body><a href='home.html'>Back</a></body></html>"


@pytest.fixture
def app(tmp_path, repo):
    a = create_app(tmp_path / "db" / "api.db")
    with TestClient(a) as c:
        assert c.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}).status_code == 201
    d = repo / ".moshpit" / "design" / "v1"
    d.mkdir(parents=True)
    (d / "home.html").write_text(SCRIPTED)
    (d / "next.html").write_text(NEXT)
    with serve(create_app(tmp_path / "db" / "api.db")) as base:
        yield f"{base}/v1/projects/demo/design/v1"


def test_a_script_in_a_served_mockup_does_not_run_and_its_links_work(app, browser):  # noqa: F811
    page = browser.new_page()
    errors = []
    page.on("console", lambda m: errors.append(m.text))
    page.goto(f"{app}/home.html", wait_until="load")
    assert page.title() == "still", errors
    page.get_by_role("link", name="Next").click()
    page.wait_for_url(f"{app}/next.html")
    page.get_by_role("link", name="Back").click()
    page.wait_for_url(f"{app}/home.html")
    assert page.title() == "still"
    page.close()
