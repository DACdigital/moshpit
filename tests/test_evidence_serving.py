"""GET /evidence/{item}/{scenario}/{run}/{name} (moshpit.flow.routes) serves files that a project's test command made."""

import os
import sqlite3
from pathlib import Path
from urllib.parse import quote

import anyio
import pytest
from fastapi.testclient import TestClient

from moshpit.api import create_app
from moshpit.flow import acceptance
from moshpit.flow.acceptance import MAX_EVIDENCE_BYTES

URL = "/v1/projects/demo/evidence"
NOT_FOUND = {"code": "EVIDENCE_NOT_FOUND", "message": "no such evidence file", "details": []}
SECRET = b"VICTIMSECRET"
PARTS = ("evidence", "demo", "R-1", "S1", "run1")


@pytest.fixture
def client(tmp_path, repo, monkeypatch):
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # the data folder is made in it
    with TestClient(create_app(tmp_path / "db" / "api.db")) as c:
        r = c.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)})
        assert r.status_code == 201, r.text
        yield c


@pytest.fixture
def data(client):
    return Path(client.app.state.runs.data_dir)


@pytest.fixture
def folder(data):
    f = data.joinpath(*PARTS)
    f.mkdir(parents=True)
    return f


def _refused(client, path):
    r = client.get(f"{URL}/{path}")
    assert r.status_code == 404 and r.json()["error"] == NOT_FOUND, r.text[:200]


@pytest.mark.parametrize("name,media", [("a.png", "image/png"), ("a.jpg", "image/jpeg"), ("a.JPEG", "image/jpeg"),
                                        ("phone--a.webm", "video/webm"), ("a.mp4", "video/mp4"),
                                        ("trace.zip", "application/zip"), ("n" * 251 + ".png", "image/png"),
                                        (".png", "image/png"), ("a%5Cb.png", "image/png")])
def test_an_evidence_file_is_served_with_its_headers(client, folder, name, media):
    (folder / name.replace("%5C", "\\")).write_bytes(b"\x89BYTES\x00")
    r = client.get(f"{URL}/R-1/S1/run1/{name}")
    assert r.status_code == 200 and r.content == b"\x89BYTES\x00"
    assert r.headers["content-type"] == media and r.headers["content-length"] == "7"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["accept-ranges"] == "bytes"


@pytest.mark.parametrize("kind", ["missing", "link out", "link to a sibling", "dangling link", "link loop", "FIFO",
                                  "folder"])
def test_what_is_not_a_plain_file_is_not_found(client, folder, tmp_path, kind):
    p = folder / "a.png"
    (tmp_path / "secret").write_bytes(SECRET)
    if kind == "link out":
        p.symlink_to(tmp_path / "secret")
    elif kind == "link to a sibling":
        (folder / "b.png").write_bytes(SECRET)
        p.symlink_to("b.png")
    elif kind == "dangling link":
        p.symlink_to(tmp_path / "none")
    elif kind == "link loop":
        p.symlink_to("a.png")
    elif kind == "FIFO":
        os.mkfifo(p)
    elif kind == "folder":
        p.mkdir()
    _refused(client, "R-1/S1/run1/a.png")


@pytest.mark.parametrize("depth", range(1, len(PARTS) + 1), ids=PARTS)
def test_a_link_in_a_folder_above_the_file_is_not_followed(client, data, folder, depth):
    """Every folder below the data folder is checked, also when the link leads to a place inside the data folder."""
    (folder / "a.png").write_bytes(SECRET)
    swapped = data.joinpath(*PARTS[:depth])
    moved = swapped.with_name("moved")
    swapped.rename(moved)
    swapped.symlink_to(moved)
    assert (folder / "a.png").read_bytes() == SECRET  # the path leads there
    _refused(client, "R-1/S1/run1/a.png")


def test_a_file_is_served_up_to_the_size_that_is_stored(client, folder):
    f = folder / "a.webm"
    f.touch()
    os.truncate(f, MAX_EVIDENCE_BYTES)  # sparse; only its last byte is asked for
    r = client.get(f"{URL}/R-1/S1/run1/a.webm", headers={"Range": "bytes=-1"})
    assert r.status_code == 206 and r.content == b"\0"
    os.truncate(f, MAX_EVIDENCE_BYTES + 1)
    _refused(client, "R-1/S1/run1/a.webm")


@pytest.mark.parametrize("name,url", [("result.json", "result.json"), ("a.html", "a.html"), ("a.svg", "a.svg"),
                                      ("png", "png"), ("a.png\n", "a.png%0A")])
def test_only_evidence_kinds_are_served(client, folder, name, url):
    (folder / name).write_bytes(SECRET)
    _refused(client, f"R-1/S1/run1/{url}")


@pytest.mark.parametrize("name", [".hidden", "S1\n"])
@pytest.mark.parametrize("at", [2, 3, 4], ids=["item", "scenario", "run"])
def test_a_folder_with_a_name_moshpit_does_not_make_is_not_served(client, data, at, name):
    parts = list(PARTS)
    parts[at] = name
    f = data.joinpath(*parts)
    f.mkdir(parents=True)
    (f / "a.png").write_bytes(SECRET)
    _refused(client, quote("/".join(parts[2:])) + "/a.png")


@pytest.mark.parametrize("header,start,body", [("bytes=2-4", 2, b"234"), ("bytes=7-", 7, b"789"),
                                               ("bytes=0-99", 0, b"0123456789"), ("bytes=-3", 7, b"789"),
                                               ("bytes=-99", 0, b"0123456789"), ("bytes=9-9", 9, b"9")])
def test_one_range_is_a_partial_answer(client, folder, header, start, body):
    """A video player seeks with a range."""
    (folder / "a.webm").write_bytes(b"0123456789")
    r = client.get(f"{URL}/R-1/S1/run1/a.webm", headers={"Range": header})
    assert r.status_code == 206 and r.content == body
    assert r.headers["content-range"] == f"bytes {start}-{start + len(body) - 1}/10"
    assert r.headers["content-length"] == str(len(body))
    assert r.headers["content-type"] == "video/webm" and r.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("header", ["bytes=10-", "bytes=99-100", "bytes=-0"])
def test_a_range_outside_the_file_is_not_satisfiable(client, folder, header):
    (folder / "a.webm").write_bytes(b"0123456789")
    r = client.get(f"{URL}/R-1/S1/run1/a.webm", headers={"Range": header})
    assert r.status_code == 416 and r.content == b"" and r.headers["content-range"] == "bytes */10"


@pytest.mark.parametrize("headers", [{"Range": h} for h in ("bytes=-", "bytes=4-2", "bytes=0-1,3-4", "bytes=a-b",
                                                            "items=0-1", "bytes=0-1x", "bytes=" + "9" * 5000 + "-")]
                         + [{"Range": "bytes=0-1", "If-Range": '"old"'}])
def test_any_other_range_header_gets_the_whole_file(client, folder, headers):
    (folder / "a.webm").write_bytes(b"0123456789")
    r = client.get(f"{URL}/R-1/S1/run1/a.webm", headers=headers)
    assert r.status_code == 200 and r.content == b"0123456789"


def _open_descriptors(path):
    found = []
    for fd in Path("/proc/self/fd").iterdir():
        try:
            found += [fd.name] if os.readlink(fd) == str(path) else []
        except FileNotFoundError:  # the descriptor of this listing
            pass
    return found


def _get(client, path, spec_version, receive, send):
    """A GET at the ASGI boundary, where a test can hold or drop the connection in the middle of the body."""
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": spec_version}, "http_version": "1.1",
             "method": "GET", "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
             "root_path": "", "headers": [(b"host", b"testserver")], "client": ("testclient", 1),
             "server": ("testserver", 80), "state": {}}
    client.portal.call(client.app, scope, receive, send)


def test_an_empty_file_is_served_and_has_no_range(client, folder):
    (folder / "a.webm").touch()
    r = client.get(f"{URL}/R-1/S1/run1/a.webm")
    assert r.status_code == 200 and r.content == b"" and r.headers["content-length"] == "0"
    r = client.get(f"{URL}/R-1/S1/run1/a.webm", headers={"Range": "bytes=-5"})
    assert r.status_code == 416 and r.headers["content-range"] == "bytes */0"


@pytest.mark.parametrize("ends", ["whole body sent", "file cut short", "disconnect message", "send fails"])
def test_a_big_file_is_streamed_and_its_descriptor_is_closed(client, folder, ends):
    f = folder / "a.webm"
    f.touch()
    os.truncate(f, 8 * 1024 * 1024)
    chunks, open_during, gone = [], [], anyio.Event()

    async def receive():
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if not message.get("body"):
            return
        chunks.append(len(message["body"]))
        open_during.append(len(_open_descriptors(f)))
        if ends == "file cut short":
            os.truncate(f, 0)
        if ends == "disconnect message":
            gone.set()
            await anyio.sleep_forever()  # a client that takes no more data
        if ends == "send fails":
            raise OSError("connection lost")

    try:
        _get(client, f"{URL}/R-1/S1/run1/a.webm", "2.4" if ends == "send fails" else "2.3", receive, send)
    except Exception:
        assert ends == "send fails"
    assert open_during[0] == 1 and _open_descriptors(f) == []
    assert max(chunks) <= 1024 * 1024  # a chunk at a time, never the whole file in memory
    if ends == "whole body sent":
        assert sum(chunks) == 8 * 1024 * 1024
    else:
        assert len(chunks) == 1


@pytest.fixture
def shown(client, tmp_path):
    """The screenshot links that the outcome page of the item gets."""
    with sqlite3.connect(tmp_path / "db" / "api.db") as c:
        c.execute("INSERT INTO scenario_set (project_id, item_id, status, scenarios, uncovered, updated_at)"
                  " VALUES ('demo', 'R-1', 'approved', '[{\"id\": \"S1\"}]', '[]', '2026-01-01')")
    c.close()

    def get():
        r = client.get("/v1/projects/demo/acceptance/items/R-1")
        assert r.status_code == 200, r.text
        return r.json()["scenarios"][0]["evidence"]["screenshot"]
    return get


def test_evidence_with_a_name_that_is_not_utf8_is_listed_and_opens(client, data, shown, tmp_path):
    long = "n" * 250  # with one bad byte and the suffix: the longest name there is
    (tmp_path / "wt").mkdir()
    make = "; ".join(f"echo {i} > \"$(printf '%s/test-s1/{n}.png' {{evidence}})\""
                     for i, n in enumerate(("a\\377", "a\\376", long + "\\377")))
    spec = {"item": "R-1", "pid": "demo", "scenarios": [{"id": "S1"}], "command": ["sh", "-c", "mkdir {evidence}/test-s1; " + make]}
    acceptance.run({}, spec, tmp_path / "wt", data, task_id="T-1", commit=None, timeout=20)
    links = shown()
    assert sorted(client.get(u).content for u in links) == [b"0\n", b"1\n", b"2\n"]


@pytest.mark.parametrize("names", [
    [b"n" * 250 + b"\xff.png", b"n" * 250 + b"\xfe.png", b"n" * 250 + b"\xfd.png"],  # the same name once stored
    [b"phone-" + b"n" * 245 + b".png"],  # "phone--" goes in front
    [b"phone-n" + "\u00e9".encode() * 122 + b".png"],  # the cut is in the middle of a character
], ids=["equal names", "viewport", "two-byte characters"])
def test_evidence_whose_stored_name_would_be_too_long_is_shortened(client, data, shown, tmp_path, names):
    (tmp_path / "wt").mkdir()
    for i, n in enumerate(names):
        assert len(n) >= 254
        (tmp_path / "wt" / os.fsdecode(n)).write_bytes(b"%d" % i)
    spec = {"item": "R-1", "pid": "demo", "scenarios": [{"id": "S1"}],
            "command": ["sh", "-c", "mkdir {evidence}/test-s1; cp *.png {evidence}/test-s1/"]}
    acceptance.run({}, spec, tmp_path / "wt", data, task_id="T-1", commit=None, timeout=20)
    assert sorted(client.get(u).content for u in shown()) == [b"%d" % i for i in range(len(names))]


def test_a_stored_file_that_has_no_link_does_not_break_the_view(client, folder, shown):
    """A run stored before names were made valid."""
    (folder / "result.json").write_text('{"outcome": "pass", "ran_at": "x", "message": "", "task_id": "T-1"}')
    (folder / "good.png").write_bytes(b"good")
    (folder / os.fsdecode(b"bad\xff.png")).write_bytes(b"bad")
    (link,) = shown()
    assert client.get(link).content == b"good"


def test_a_scenario_id_with_a_newline_is_refused():
    """The id is a folder name and a part of the evidence link."""
    with pytest.raises(acceptance.GateError, match="a unique id like S1"):
        acceptance.clean_scenarios([{"id": "S1\n", "title": "t", "given": "g", "when": "w", "then": "t", "covers": [1]}], [1])
