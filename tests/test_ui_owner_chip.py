"""The header chip for the unset label seat says who is missing and does not look like a warning.

Skipped when playwright, a browser or ui/dist is missing (CI builds the UI and installs chromium)."""

import shutil
import socket
import threading
from pathlib import Path

import pytest

from moshpit import seats
from tests.ui_demo import DEMO_ID, seed_demo
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"


@pytest.fixture(scope="module")
def base_url(tmp_path_factory):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    from moshpit.api import create_app

    tmp = tmp_path_factory.mktemp("owner-chip")
    path = tmp / "m.db"
    seed_demo(path, tmp / "repo")  # the demo project has no seats configured, so the chip shows
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(path, ui_dist=DIST), host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    until(lambda: server.started, "the test server started", observe=lambda: f"started={server.started}")
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    t.join(timeout=5)


@pytest.fixture(scope="module")
def browser():
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception:
            chrome = shutil.which("google-chrome") or shutil.which("chromium")
            if not chrome:
                pytest.skip("no browser for playwright")
            try:
                b = p.chromium.launch(executable_path=chrome)
            except Exception as e:
                pytest.skip(f"cannot start a browser: {e}")
        yield b
        b.close()


@pytest.mark.parametrize("width", [360, 1280])
def test_the_owner_chip_is_neutral_and_names_the_seat_and_file(browser, base_url, width):
    ctx = browser.new_context(viewport={"width": width, "height": 800})
    page = ctx.new_page()
    try:
        page.goto(f"{base_url}/#/p/{DEMO_ID}/")
        chips = page.locator("header.top .chip")
        # the Seats chip renders once the project detail has loaded; this change does not touch it
        chips.filter(has_text="Seats").first.wait_for()
        owner = chips.filter(has_text="Project owner not set")
        assert owner.count() == 1, f"no 'Project owner not set' chip in the header at {width}px"
        chip = owner.first
        assert "warn" not in (chip.get_attribute("class") or "").split(), "the chip still uses the warning colour"
        title = chip.get_attribute("title") or ""
        assert DEMO_ID in title, f"the tooltip does not name the project id: {title!r}"
        assert "seats: {label: {kind: human, name: Your name}}" in title, f"the tooltip does not give the config shape: {title!r}"
        assert "integrations.yaml" in title, f"the tooltip does not name the file: {title!r}"
    finally:
        ctx.close()


def test_the_tooltip_instruction_resolves_to_an_owner(tmp_path):
    """The config line the tooltip tells the user to add really works: an owner of kind human, no ConfigError.

    The line is taken from the tooltip template in ui/src/Shell.tsx, the one source, so this check
    cannot drift from what the chip actually shows."""
    tsx = (Path(__file__).resolve().parents[1] / "ui" / "src" / "Shell.tsx").read_text(encoding="utf-8")
    _, sep, tail = tsx.partition("under ${pid}: ")
    assert sep, "the owner chip tooltip no longer names the project id, the check lost its source line"
    line = tail.split("`", 1)[0].strip()
    assert line.startswith("seats: "), f"the tooltip no longer gives a seats config line: {line!r}"
    data = tmp_path / "data"
    data.mkdir()
    (data / "integrations.yaml").write_text(f"{DEMO_ID}:\n  {line}\n")
    out = seats.resolve(data, DEMO_ID, roles=set(), lead_role=None)
    assert out["label"] == {"kind": "human", "name": "Your name", "role": None, "source": "configured"}