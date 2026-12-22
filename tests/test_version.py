"""The version a user sees: `moshpit --version`, the overview JSON and the text in the UI.

The version is monkeypatched everywhere: a test never asserts a real number."""

import shutil
import socket
import threading
from importlib.metadata import PackageNotFoundError
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import moshpit
from moshpit.api import create_app
from moshpit.cli import main
from tests.ui_demo import seed_demo
from tests.waiting import until

DIST = Path(__file__).resolve().parents[1] / "ui" / "dist"
FAKE = "9.8.7"


def test_version_flag_prints_the_name_and_the_version(monkeypatch, capsys):
    monkeypatch.setattr(moshpit, "__version__", FAKE)
    with pytest.raises(SystemExit) as e:
        main(["--version"])
    assert e.value.code == 0
    assert capsys.readouterr().out == f"moshpit {FAKE}\n"


def test_the_version_is_read_from_the_installed_package(monkeypatch):
    import importlib

    seen = []
    monkeypatch.setattr("importlib.metadata.version", lambda name: seen.append(name) or "4.5.6")
    try:
        importlib.reload(moshpit)
        assert moshpit.__version__ == "4.5.6"
        assert seen == ["moshpit"]
    finally:
        monkeypatch.undo()
        importlib.reload(moshpit)


def test_a_checkout_that_is_not_installed_says_0_0_0(monkeypatch):
    import importlib

    def missing(name):
        raise PackageNotFoundError(name)

    monkeypatch.setattr("importlib.metadata.version", missing)
    try:
        importlib.reload(moshpit)
        assert moshpit.__version__ == "0.0.0"
    finally:
        monkeypatch.undo()
        importlib.reload(moshpit)


def test_overview_carries_the_version(tmp_path, monkeypatch):
    monkeypatch.setattr(moshpit, "__version__", FAKE)
    with TestClient(create_app(tmp_path / "m.db")) as c:
        assert c.get("/v1/overview").json()["version"] == FAKE


def test_the_api_docs_state_the_same_version(tmp_path, monkeypatch):
    monkeypatch.setattr(moshpit, "__version__", FAKE)
    with TestClient(create_app(tmp_path / "m.db")) as c:
        assert c.get("/openapi.json").json()["info"]["version"] == FAKE


@pytest.fixture
def app_url(tmp_path):
    if not (DIST / "index.html").exists():
        pytest.skip("ui/dist is not built (cd ui && npm run build)")
    import uvicorn

    path = tmp_path / "m.db"
    seed_demo(path, tmp_path / "repo")
    app = create_app(path, ui_dist=DIST)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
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


def test_the_shell_shows_the_version(browser, app_url, monkeypatch):
    monkeypatch.setattr(moshpit, "__version__", FAKE)
    page = browser.new_page()
    try:
        page.goto(f"{app_url}/")
        page.get_by_text(f"moshpit v{FAKE}", exact=True).wait_for()
    finally:
        page.close()
