from pathlib import Path

from fastapi.testclient import TestClient

from moshpit.api import create_app

WIZARD = Path(__file__).parent.parent / "ui" / "src" / "screens" / "Wizard.tsx"


def test_wizard_never_says_typing_helps_for_an_error_a_typed_path_gets_too():
    """A typed path gets the same guard as the dialog's, so "type the path instead" is false after a PATH_* error."""
    src = WIZARD.read_text()
    assert "You can type the path instead" not in src
    assert "PATH_OUTSIDE_ROOTS" in src and "fs.roots" in src  # the way out is named


def make_dist(path):
    (path / "assets").mkdir(parents=True)
    (path / "index.html").write_text("<!doctype html><title>moshpit</title><div id=root></div>")
    (path / "assets" / "app.js").write_text("console.log(1)")
    return path


def test_ui_served_with_spa_fallback_and_api_intact(tmp_path):
    dist = make_dist(tmp_path / "dist")
    with TestClient(create_app(tmp_path / "db" / "m.db", ui_dist=dist)) as c:
        assert "<title>moshpit</title>" in c.get("/").text
        assert c.get("/assets/app.js").text == "console.log(1)"
        assert "<title>moshpit</title>" in c.get("/projects/demo/discovery").text  # SPA route
        assert c.get("/v1/health").json()["status"] == "ok"
        assert c.get("/v1/projects").json() == {"items": []}
        r = c.get("/v1/nope")
        assert r.status_code == 404 and "<title>" not in r.text  # API 404s stay JSON-ish, never index.html
        assert c.get("/assets/missing.js").status_code == 404


def test_no_ui_when_dist_missing(tmp_path):
    with TestClient(create_app(tmp_path / "db" / "m.db", ui_dist=tmp_path / "nodist")) as c:
        assert c.get("/").status_code == 404
        assert c.get("/v1/health").status_code == 200


def test_list_runs_empty(tmp_path):
    with TestClient(create_app(tmp_path / "db" / "m.db", ui_dist=tmp_path / "nodist")) as c:
        assert c.get("/v1/projects/none/runs").status_code in (200, 404)
