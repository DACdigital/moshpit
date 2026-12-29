import html
from pathlib import Path

import pytest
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


README = Path(__file__).parent.parent / "README.md"
BUILD = "(cd ui && npm install && npm run build)"  # in a page, & is written &amp;


@pytest.mark.parametrize("path", ["/", "/projects/demo/discovery", "/phones/"])
def test_without_a_built_ui_a_page_says_how_to_build_it(tmp_path, path):
    with TestClient(create_app(tmp_path / "db" / "m.db", ui_dist=tmp_path / "nodist")) as c:
        r = c.get(path)
    assert r.status_code == 404 and r.headers["content-type"].startswith("text/html")
    text = html.unescape(r.text)
    assert "The UI is not built yet" in text and "reload" in text
    assert BUILD in text and BUILD in README.read_text()
    assert 'name="viewport"' in text
    assert str(tmp_path) not in text  # a phone that is not signed in reads this page


@pytest.mark.parametrize(("method", "path"), [("GET", "/v1"), ("GET", "/v1/nope"), ("GET", "/assets/missing.js"),
                                              ("GET", "/notes.d//"), ("POST", "/nope")])
def test_without_a_built_ui_every_other_unknown_path_keeps_its_404(tmp_path, method, path):
    with TestClient(create_app(tmp_path / "db" / "m.db", ui_dist=tmp_path / "nodist")) as c:
        r = c.request(method, path)
    assert r.status_code == 404 and r.json() == {"detail": "Not Found"}


def test_a_reload_after_the_build_shows_the_ui(tmp_path):
    dist = tmp_path / "dist"
    with TestClient(create_app(tmp_path / "db" / "m.db", ui_dist=dist)) as c:
        assert "not built" in c.get("/projects/demo").text
        make_dist(dist)
        r = c.get("/projects/demo")
        assert r.status_code == 200 and "<title>moshpit</title>" in r.text
        assert c.get("/assets/app.js").text == "console.log(1)"
        assert c.get("/v1/nope").json() == {"detail": "Not Found"}
        # read as the UI files read it: a 404, not a redirect back to itself
        assert c.get("/notes.d//", follow_redirects=False).status_code == 404


def test_an_index_that_the_ui_files_refuse_is_redirected_to_only_once(tmp_path):
    dist = tmp_path / "dist"
    with TestClient(create_app(tmp_path / "db" / "m.db", ui_dist=dist)) as c:
        dist.mkdir()
        (tmp_path / "outside.html").write_text("<title>elsewhere</title>")
        (dist / "index.html").symlink_to(tmp_path / "outside.html")  # a file, but not one of the folder
        assert c.get("/", follow_redirects=False).is_redirect
        r = c.get("/", follow_redirects=False)
    assert r.status_code == 404 and r.json() == {"detail": "Not Found"}


@pytest.mark.parametrize("named", [False, True], ids=["ui/dist", "MOSHPIT_UI_DIST"])
def test_the_page_does_not_offer_the_build_for_a_folder_of_your_own(tmp_path, monkeypatch, named):
    monkeypatch.setenv("MOSHPIT_UI_DIST", str(tmp_path / "pages"))  # a folder given to create_app wins over it
    if named:
        app = create_app(tmp_path / "db" / "m.db")
    else:
        app = create_app(tmp_path / "db" / "m.db", ui_dist=tmp_path / "pages")
    with TestClient(app) as c:
        text = c.get("/").text
    assert ("npm run build" in text) is not named and ("MOSHPIT_UI_DIST" in text) is named
    assert str(tmp_path) not in text


def test_list_runs_empty(tmp_path):
    with TestClient(create_app(tmp_path / "db" / "m.db", ui_dist=tmp_path / "nodist")) as c:
        assert c.get("/v1/projects/none/runs").status_code in (200, 404)
