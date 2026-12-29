"""The project page of a project that uses git-lfs says that moshpit does not push it, on a phone and on a desktop.

Skipped when playwright, a browser or ui/dist is missing."""

import os

import pytest

from tests.conftest import run_git
from tests.test_ui_mobile import DEMO_ID, PHONE, base_url, browser  # noqa: F401

NOTE = "This project uses git-lfs, and moshpit does not push such a project: push it yourself."


@pytest.mark.parametrize("size", [PHONE, {"width": 1280, "height": 800}], ids=["390", "1280"])
def test_the_project_page_states_the_push_limit_of_git_lfs(base_url, browser, tmp_path_factory, size):  # noqa: F811
    repo = next(tmp_path_factory.getbasetemp().glob("mobile*/repo"))
    page = browser.new_page(viewport=size)
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}")
        page.wait_for_selector("main.content section")
        assert page.get_by_text(NOTE).count() == 0
        run_git(repo, "config", "filter.lfs.required", "true")
        page.reload()
        page.get_by_text(NOTE).wait_for()
        if shot := os.environ.get("SHOT"):
            page.screenshot(path=f"{shot}-{size['width']}.png")
        assert page.evaluate("document.documentElement.scrollWidth - window.innerWidth") <= 0
    finally:
        if "lfs" in (repo / ".git" / "config").read_text():
            run_git(repo, "config", "--remove-section", "filter.lfs")
        page.close()
