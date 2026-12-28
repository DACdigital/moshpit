"""One Host and Origin check stands in front of every route: HTTP, websocket, the event stream, the built UI and
/mcp. The route table is walked, so a route added later is covered or fails here."""

import re

import pytest
from fastapi import WebSocket
from fastapi.testclient import TestClient
from starlette.routing import Mount, WebSocketRoute
from starlette.websockets import WebSocketDisconnect

from moshpit.api import create_app

OWN = "http://127.0.0.1:8765"
NAME_REFUSED = "open moshpit by its IP address or localhost"


async def _socket(ws: WebSocket):
    await ws.accept()
    await ws.send_text("hello")
    await ws.close()


@pytest.fixture
def app(tmp_path):
    """The full app, with a built UI (so the static mount exists) and a websocket route (the product has none yet)."""
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><title>ui</title>")
    app = create_app(tmp_path / "db" / "m.db", ui_dist=dist)
    app.add_api_websocket_route("/v1/test-ws", _socket)
    app.router.routes.insert(0, app.router.routes.pop())  # before the UI mount, which would claim the path
    return app


def _walk(routes, prefix=""):
    for r in routes:
        if hasattr(r, "original_router"):  # include_router: the routes of the included router, under its prefix
            yield from _walk(r.original_router.routes, prefix + r.include_context.prefix)
        else:
            yield prefix, r


def _calls(app):
    """(method, path) of every route; a websocket route has method "WS"."""
    for prefix, r in _walk(app.routes):
        path = re.sub(r"\{[^}]*\}", "x", prefix + r.path)
        if isinstance(r, WebSocketRoute):
            yield "WS", path
        elif isinstance(r, Mount):
            yield "GET", path + "/index.html"
        else:
            for method in sorted(r.methods or ("GET", "POST", "DELETE")):  # /mcp takes any method
                yield method, path


def _refusal(client, method, path, headers, authority="127.0.0.1:8765"):
    """What a refused request answers, or None when the request got past the check."""
    if method == "WS":
        try:
            with client.websocket_connect(f"ws://{authority}{path}", headers=headers) as ws:
                ws.receive_text()
        except WebSocketDisconnect as e:
            return e.code
        return None
    r = client.request(method, path, headers=headers)
    if r.status_code != 403:
        return None
    return "403" if method == "HEAD" else r.json()["error"]["code"]


@pytest.mark.parametrize(("headers", "code"), [
    ({"host": "evil.example", "origin": "http://evil.example", "sec-fetch-site": "same-origin"}, "FOREIGN_HOST"),
    ({"origin": "http://evil.example"}, "FOREIGN_ORIGIN"),
])
def test_every_route_refuses_a_foreign_host_and_a_foreign_origin(app, headers, code):
    calls = list(_calls(app))
    assert {("GET", "/v1/health"), ("GET", "/v1/projects/x/events"), ("GET", "/index.html"), ("WS", "/v1/test-ws"),
            ("POST", "/mcp"), ("POST", "/v1/projects/x/approvals/x/decide")} <= set(calls)
    passed = []
    with TestClient(app, base_url=OWN) as c:
        for method, path in calls:
            got = _refusal(c, method, path, headers, authority=headers.get("host", "127.0.0.1:8765"))
            if got not in ((1008,) if method == "WS" else (code, "403")):
                passed.append((method, path, got))
    assert passed == []


@pytest.fixture
def client(app):
    with TestClient(app, base_url=OWN) as c:
        yield c


@pytest.mark.parametrize("host", [
    "localhost", "localhost:8765", "LocalHost:1", "127.0.0.1", "127.0.0.1:8765", "127.0.0.2", "[::1]", "[::1]:8765",
])
def test_localhost_and_a_loopback_address_are_answered_on_the_computers_side(client, host):
    assert client.get("/v1/health", headers={"host": host}).status_code == 200


@pytest.mark.parametrize("host", ["192.168.1.20:8797", "10.0.0.5", "[fe80::1]:8797", "203.0.113.7:8797"])
def test_a_literal_ip_address_goes_on_to_the_sign_in_on_the_phones_side(client, host):
    r = client.get("http://192.168.1.20:8797/v1/health", headers={"host": host, "origin": f"http://{host}"})
    assert (r.status_code, r.json()["error"]["code"]) == (401, "PHONE_NOT_SIGNED_IN")


@pytest.mark.parametrize("host", [
    "", "evil.example", "evil.example:8765", "127.0.0.1.evil.example", "localhost.evil.example", "localhost.",
    "moshpit.local:8797", "127.1", "2130706433", "0127.0.0.1", "::1", "[127.0.0.1]", "[::1%eth0]:1", "[::1",
    "127.0.0.1:", "127.0.0.1:0", "127.0.0.1:65536", "127.0.0.1:x", "127.0.0.1:80:80", "user@127.0.0.1",
    "127.0.0.1/x", " 127.0.0.1 x", "127.0.0.1,evil.example",
])
def test_any_other_host_is_refused_with_how_to_open_it(client, host):
    r = client.get("/v1/health", headers={"host": host})
    assert r.status_code == 403, r.text
    assert r.json() == {"error": {"code": "FOREIGN_HOST", "message": NAME_REFUSED, "details": []}}


@pytest.mark.parametrize("raw", [[], [(b"host", b"127.0.0.1"), (b"host", b"127.0.0.1")],
                                 [(b"host", b"127.0.0.1"), (b"host", b"evil.example")]])
def test_a_missing_or_doubled_host_is_refused(app, raw):
    assert _raw_status(app, raw) == 403


@pytest.mark.parametrize("raw", [
    [(b"origin", b"http://127.0.0.1"), (b"origin", b"http://127.0.0.1")],
    [(b"origin", b"http://127.0.0.1"), (b"origin", b"http://evil.example")],
    [(b"sec-fetch-site", b"same-origin"), (b"sec-fetch-site", b"cross-site")],
])
def test_a_doubled_origin_or_fetch_site_is_refused(app, raw):
    assert _raw_status(app, [(b"host", b"127.0.0.1"), *raw]) == 403


def _raw_status(app, headers):
    """Call the app with exactly these header lines; a client library would add or merge a Host of its own."""
    import asyncio

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
             "path": "/v1/health", "raw_path": b"/v1/health", "query_string": b"", "root_path": "",
             "headers": headers, "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8765), "state": {}}
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    return sent[0]["status"]


@pytest.mark.parametrize(("host", "origin"), [
    ("127.0.0.1:8765", "http://127.0.0.1:8765"), ("localhost:8765", "http://localhost:8765"),
    ("[::1]:8765", "http://[::1]:8765"),
    ("127.0.0.1", "http://127.0.0.1:80"), ("LOCALHOST:8765", "http://localhost:8765"),
    ("[0:0:0:0:0:0:0:1]:8765", "http://[::1]:8765"),  # two spellings of one address
])
def test_the_requests_own_origin_is_answered(client, host, origin):
    assert client.get("/v1/health", headers={"host": host, "origin": origin}).status_code == 200


@pytest.mark.parametrize("origin", [
    "null", "", "http://127.0.0.1:5173", "http://localhost:8765", "https://127.0.0.1:8765", "http://127.0.0.1",
    "http://127.0.0.1:8765/", "http://evil.example:8765", "127.0.0.1:8765", "ws://127.0.0.1:8765",
])
def test_another_origin_is_refused(client, origin):
    r = client.get("/v1/health", headers={"origin": origin})
    assert r.status_code == 403 and r.json()["error"]["code"] == "FOREIGN_ORIGIN", r.text


LINK = {"sec-fetch-mode": "navigate", "sec-fetch-dest": "document"}


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
def test_a_link_from_another_page_opens_the_ui(client, site):
    r = client.get("/", headers={**LINK, "sec-fetch-site": site})
    assert r.status_code == 200 and "<title>ui</title>" in r.text


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
@pytest.mark.parametrize(("method", "extra"), [
    ("GET", {}),  # a script, image or fetch of another page
    ("GET", {"sec-fetch-mode": "no-cors", "sec-fetch-dest": "image"}),
    ("GET", {"sec-fetch-mode": "navigate", "sec-fetch-dest": "iframe"}),  # a frame is no top-level link
    ("GET", {"sec-fetch-mode": "no-cors", "sec-fetch-dest": "document"}),  # a document, but no navigation
    ("POST", LINK),  # a form
])
def test_anything_else_from_another_page_is_refused(client, site, method, extra):
    r = client.request(method, "/v1/projects", headers={**extra, "sec-fetch-site": site})
    assert r.status_code == 403 and r.json()["error"]["code"] == "FOREIGN_ORIGIN", r.text


@pytest.mark.parametrize("headers", [{}, {"sec-fetch-site": "same-origin"}, {"sec-fetch-site": "none"}])
def test_a_request_with_no_origin_is_answered(client, headers):
    assert client.get("/v1/projects", headers=headers).status_code == 200


@pytest.mark.parametrize(("socket", "origin"), [("ws", OWN), ("wss", "https://127.0.0.1:8765")])
def test_the_ui_own_websocket_is_accepted(client, socket, origin):
    with client.websocket_connect(f"{socket}://127.0.0.1:8765/v1/test-ws", headers={"origin": origin}) as ws:
        assert ws.receive_text() == "hello"


@pytest.mark.parametrize(("path", "headers", "status"), [
    ("/", {}, 200), ("/v1/projects", {}, 200), ("/v1/no-such-route", {}, 404),
    ("/v1/health", {"host": "evil.example"}, 403), ("/v1/health", {"origin": "null"}, 403),
])
def test_every_answer_is_sent_with_x_frame_options_sameorigin(client, path, headers, status):
    r = client.get(path, headers=headers)
    assert r.status_code == status, r.text
    assert r.headers.get_list("x-frame-options") == ["SAMEORIGIN"]
