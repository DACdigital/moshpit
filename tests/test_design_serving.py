"""GET /design/v{version}/{name} serves files that an agent writes in the project repository."""

import os

import pytest
from fastapi.testclient import TestClient

from moshpit.api import create_app
from moshpit.flow.render import MAX_HTML_BYTES, MAX_PNG_BYTES

URL = "/v1/projects/demo/design"
PAGE_CSP = "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:"
NOT_FOUND = {"code": "FILE_NOT_FOUND", "message": "no such file", "details": []}
SECRET = b"VICTIMSECRET"


@pytest.fixture
def client(tmp_path, repo):
    with TestClient(create_app(tmp_path / "db" / "api.db")) as c:
        r = c.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)})
        assert r.status_code == 201, r.text
        yield c


@pytest.fixture
def folder(client, repo):
    f = repo / ".moshpit" / "design" / "v1"
    f.mkdir(parents=True)
    return f


@pytest.fixture
def outside(tmp_path):
    """A folder outside the repository that holds what a link would leak."""
    f = tmp_path / "outside"
    for d in (f, f / "v1", f / "design" / "v1"):
        d.mkdir(parents=True, exist_ok=True)
        (d / "a.html").write_bytes(SECRET)
    return f


@pytest.mark.parametrize("name,media,csp", [("a.html", "text/html; charset=utf-8", PAGE_CSP),
                                            ("a.phone.png", "image/png", None)])
def test_a_design_file_is_served_with_its_headers(client, folder, name, media, csp):
    (folder / name).write_bytes(b"\x89BYTES\x00")
    r = client.get(f"{URL}/v1/{name}")
    assert r.status_code == 200 and r.content == b"\x89BYTES\x00"
    assert r.headers["content-type"] == media
    assert r.headers.get("content-security-policy") == csp
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "no-cache"


def _refused(client, path):
    r = client.get(f"{URL}/{path}")
    assert r.status_code == 404 and r.json()["error"] == NOT_FOUND, r.text[:200]


@pytest.mark.parametrize("kind", ["missing", "link out", "link to a sibling", "dangling link", "link loop", "FIFO",
                                  "folder"])
def test_what_is_not_a_plain_file_is_not_found(client, folder, outside, kind):
    p = folder / "a.html"
    if kind == "link out":
        p.symlink_to(outside / "a.html")
    elif kind == "link to a sibling":
        (folder / "b.html").write_bytes(SECRET)
        p.symlink_to("b.html")
    elif kind == "dangling link":
        p.symlink_to(outside / "none")
    elif kind == "link loop":
        p.symlink_to("a.html")
    elif kind == "FIFO":
        os.mkfifo(p)
    elif kind == "folder":
        p.mkdir()
    _refused(client, "v1/a.html")


@pytest.mark.parametrize("link", ["v1", "design", ".moshpit"])
def test_a_link_in_a_folder_above_the_file_is_not_followed(client, repo, outside, link):
    """An agent can swap a whole folder for a link: every folder below the repository root is checked."""
    moshpit = repo / ".moshpit"
    if link == "v1":
        (moshpit / "design").mkdir(parents=True)
        (moshpit / "design" / "v1").symlink_to(outside / "v1")
    elif link == "design":
        (moshpit / "design").symlink_to(outside)
    else:
        moshpit.rename(repo / "moved")
        moshpit.symlink_to(outside)
    assert (moshpit / "design" / "v1" / "a.html").read_bytes() == SECRET  # the path leads there
    _refused(client, "v1/a.html")


@pytest.mark.parametrize("name,cap", [("a.html", MAX_HTML_BYTES), ("a.png", MAX_PNG_BYTES)])
def test_a_file_is_served_up_to_the_size_the_renderer_accepts(client, folder, name, cap):
    with (folder / name).open("wb") as f:
        f.truncate(cap)
    r = client.get(f"{URL}/v1/{name}")
    assert r.status_code == 200 and len(r.content) == cap
    os.truncate(folder / name, cap + 1)
    _refused(client, f"v1/{name}")


@pytest.mark.parametrize("name,url", [("screens.yaml", "screens.yaml"), ("A.html", "A.html"),
                                      (".a.html", ".a.html"), ("a.html\n", "a.html%0A")])
def test_only_html_and_png_names_are_served(client, folder, name, url):
    (folder / name).write_bytes(SECRET)
    _refused(client, f"v1/{url}")


@pytest.mark.parametrize("version", [2, -1, 10 ** 300])
def test_a_version_without_a_folder_is_not_found(client, folder, version):
    _refused(client, f"v{version}/a.html")
