"""The phone address: nothing answers without a sign-in, except the page and the sign-in itself. Which side a request
came in on is the address of the socket, never a header."""

import asyncio
import http.client
from urllib.parse import unquote

import pytest
from fastapi import WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from moshpit import phones
from moshpit.api import create_app
from tests.phone_helpers import COMPUTER, COOKIE, LAN, database, sign_in
from tests.test_host_guard import _calls
from tests.two_sided import PHONE_SIDE, TwoSided, phone_socket
from tests.ui_server import bound_socket, serve

FORGED = {"x-forwarded-for": "127.0.0.1", "x-forwarded-host": "127.0.0.1", "x-forwarded-proto": "http",
          "forwarded": "for=127.0.0.1;host=127.0.0.1", "x-real-ip": "127.0.0.1", "sec-fetch-site": "none"}


async def _socket(ws: WebSocket):
    await ws.accept()
    await ws.send_text("hello")
    await ws.close()


@pytest.fixture
def app(tmp_path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "fonts").mkdir()
    (dist / "index.html").write_text("<!doctype html><title>ui</title>")
    (dist / "assets" / "a.js").write_text("1")
    (dist / "fonts" / "f.ttf").write_text("font")
    (dist / "other.txt").write_text("other")
    app = create_app(tmp_path / "db" / "m.db", ui_dist=dist)
    app.add_api_websocket_route("/v1/test-ws", _socket)
    app.router.routes.insert(0, app.router.routes.pop())  # before the UI mount, which would claim the path
    return app


@pytest.fixture
def client(app):
    """Requests with a path go to the computer's own address; one with a full LAN url comes from a phone."""
    with TestClient(app, base_url=COMPUTER) as c:
        yield c


def _code(answer):
    return answer.status_code, answer.json()["error"]["code"]


@pytest.mark.parametrize("headers", [
    {}, FORGED, {**FORGED, "host": "127.0.0.1:8765"}, {**FORGED, "host": "localhost"},
    {"cookie": f"{COOKIE}="}, {"cookie": f"{COOKIE}=wrong; {COOKIE}_2=x"}, {"authorization": "MCP"},
], ids=["plain", "forged", "loopback-host", "localhost-host", "empty-cookie", "wrong-cookie", "mcp-token"])
def test_every_route_needs_a_sign_in(app, client, headers):
    """The route table is walked, so a route added later is covered."""
    if "authorization" in headers:
        headers = {"authorization": f"Bearer {app.state.mcp_token}"}
    authority = headers.get("host", "192.168.1.20:8765")
    calls = {(m, p) for m, p in _calls(app) if (m, p) not in {("GET", "/index.html"), ("POST", "/v1/phone/sign-in")}}
    assert {("GET", "/v1/health"), ("GET", "/docs"), ("GET", "/openapi.json"), ("POST", "/mcp"),
            ("POST", "/v1/phones/code"), ("GET", "/v1/projects/x/events")} <= calls
    answered = []
    for method, path in calls:
        if method == "WS":
            with pytest.raises(WebSocketDisconnect), client.websocket_connect(f"ws://192.168.1.20:8765{path}", headers=headers) as ws:
                ws.receive_text()
            continue
        r = client.request(method, LAN + path, headers={"origin": f"http://{authority}", **headers})
        if r.status_code != 401:
            answered.append((method, path, r.status_code))
    assert answered == []


def test_the_page_opens_without_a_sign_in_and_nothing_beside_it(client):
    for path, text in (("/", "ui"), ("/index.html", "ui"), ("/assets/a.js", "1"), ("/fonts/f.ttf", "font")):
        r = client.get(LAN + path)
        assert (r.status_code, text in r.text) == (200, True), path
    for path in ("/other.txt", "/assets", "/roadmap", "//", "/v1", "/v1/phone/sign-in", "/index.html/", "/ASSETS/a.js"):
        assert client.get(LAN + path).status_code == 401, path
    assert client.post(LAN + "/assets/a.js", headers={"origin": LAN}).status_code == 401  # reading only


@pytest.mark.parametrize("path", ["/assets/../v1/projects", "/assets/%2e%2e/v1/projects", "/assets/..%2fv1/projects",
                                  "/assets//v1/projects", "/fonts/%2e%2e/%2e%2e/db/m.db", "/assets/%0a/../../db/m.db"])
def test_a_path_through_the_open_folders_reaches_no_route_and_no_other_file(app, path):
    status, body = _raw(app, path)
    assert status == 404 or b"<title>ui</title>" in body, body


def _raw(app, path, server=("192.168.1.20", 8765)):
    """The status and body of a GET with exactly this path and server address."""
    said = []

    async def receive():
        await asyncio.sleep(0)
        return {"type": "http.disconnect"} if said else {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        said.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "http_version": "1.1", "method": "GET",
             "scheme": "http", "path": unquote(path), "raw_path": path.encode(), "root_path": "", "query_string": b"",
             "headers": [(b"host", b"127.0.0.1:8765")], "client": ("127.0.0.1", 5), "server": server}
    asyncio.run(app(scope, receive, send))
    return said[0]["status"], b"".join(m.get("body", b"") for m in said)


@pytest.mark.parametrize(("server", "status"), [
    (("127.0.0.1", 8765), 200), (("127.0.0.2", 8765), 200), (("::1", 8765), 200),
    (None, 401), (("192.168.1.20", 8765), 401), (("localhost", 8765), 401), (("/run/moshpit.sock", None), 401),
    (("0.0.0.0", 8765), 401), (("", 8765), 401), (("::ffff:192.168.1.20", 8765), 401),
])
def test_only_a_loopback_socket_is_the_computer(app, server, status):
    assert _raw(app, "/v1/projects", server)[0] == status


def test_a_signed_in_phone_reads_and_writes(app, client):
    assert client.get(LAN + "/v1/projects").status_code == 401
    phone = sign_in(app)
    assert client.get(LAN + "/v1/projects", headers=phone["read"]).json() == {"items": []}
    r = client.post(LAN + "/v1/projects", json={"name": ""}, headers=phone["write"])
    assert r.status_code == 422, r.text  # the route ran and judged the body


def test_a_write_needs_the_cookie_the_key_and_the_pages_own_origin(app, client):
    phone, other = sign_in(app), sign_in(app, "Tablet")
    good = phone["write"]
    without = lambda name: {k: v for k, v in good.items() if k != name}  # noqa: E731
    for headers, expected in (
        (without("cookie"), (401, "PHONE_NOT_SIGNED_IN")),
        (without("x-moshpit-phone-key"), (401, "PHONE_NOT_SIGNED_IN")),
        ({**good, "x-moshpit-phone-key": other["made"].key}, (401, "PHONE_NOT_SIGNED_IN")),
        ({**good, "x-moshpit-phone-key": phone["made"].cookie}, (401, "PHONE_NOT_SIGNED_IN")),
        (without("origin"), (403, "FOREIGN_ORIGIN")),
        ({**good, "origin": "http://192.168.1.20:3000"}, (403, "FOREIGN_ORIGIN")),
        ({**good, "origin": "null"}, (403, "FOREIGN_ORIGIN")),
    ):
        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
            assert _code(client.request(method, LAN + "/v1/projects", json={"name": ""}, headers=headers)) == expected


def test_every_write_route_needs_the_key(app, client):
    """The route table is walked: the cookie alone, which another port of the computer could receive, writes nothing."""
    phone = sign_in(app)
    headers = {**phone["read"], "origin": LAN}
    writes = {(m, p) for m, p in _calls(app) if m not in ("GET", "HEAD", "WS")} - {("POST", "/v1/phone/sign-in")}
    assert len(writes) > 50
    answered = [(m, p) for m, p in writes if client.request(m, LAN + p, headers=headers).status_code != 401]
    assert answered == []


def test_the_routes_for_the_persons_own_page_answer_a_signed_in_phone(app, client):
    """These refuse other pages on the computer. A browser sends no Sec-Fetch-Site to a plain http address, so a GET
    from a phone has nothing to show but its sign-in."""
    phone = sign_in(app)
    calls = (("GET", "/v1/projects/x/commands"), ("GET", "/v1/projects/x/discovery/sessions"),
             ("GET", "/v1/projects/x/discovery/sessions/import"), ("POST", "/v1/projects/x/github-main/look"),
             ("POST", "/v1/projects/x/acceptance/items/R-1/waive"), ("POST", "/v1/projects/x/acceptance/items/R-1/retry"))
    for method, path in calls:
        kw = {"json": {"note": "n"}, "headers": phone["write"]} if method == "POST" else {"headers": phone["read"]}
        assert _code(client.request(method, LAN + path, **kw)) == (404, "PROJECT_NOT_FOUND"), path
        assert client.request(method, path, json={"note": "n"}).status_code == 403, path  # not moshpit's own page


def test_what_stays_on_the_computer(app, client):
    phone = sign_in(app)
    for method, path in (("GET", "/v1/phones"), ("POST", "/v1/phones/code"), ("POST", "/v1/phones/x/end"),
                         ("POST", "/v1/phones/end-all"), ("POST", "/v1/fs/choose-folder")):
        for host in ("192.168.1.20:8765", "127.0.0.1:8765"):
            headers = {**phone["write"], "host": host, "origin": f"http://{host}"}
            assert _code(client.request(method, LAN + path, headers=headers)) == (403, "COMPUTER_ONLY"), path
    for path in ("/mcp", "/mcp/", "/mcp/x"):
        headers = {**phone["write"], "authorization": f"Bearer {app.state.mcp_token}"}
        assert client.post(LAN + path, headers=headers, json={}).status_code == 404


def test_a_websocket_is_refused_also_for_a_signed_in_phone(app, client):
    with pytest.raises(WebSocketDisconnect) as e, client.websocket_connect(
            "ws://192.168.1.20:8765/v1/test-ws", headers=sign_in(app)["read"]) as ws:
        ws.receive_text()
    assert e.value.code == 1008


def test_an_ended_phone_is_refused_at_once_and_the_others_go_on(app, client):
    one, two = sign_in(app), sign_in(app, "Tablet")
    conn = database(app)
    phones.end(conn, phones.listed(conn, 0)[-1].id, "computer")
    conn.close()
    assert _code(client.get(LAN + "/v1/projects", headers=one["read"])) == (401, "PHONE_NOT_SIGNED_IN")
    assert client.get(LAN + "/v1/projects", headers=two["read"]).status_code == 200


def test_a_request_counts_as_use(app, client):
    phone = sign_in(app)
    conn = database(app)
    conn.execute("UPDATE phone SET last_used_at = last_used_at - 1000, signed_in_at = signed_in_at - 1000")
    conn.commit()
    before = phones.listed(conn, 0)[0].last_used_at
    client.get(LAN + "/v1/projects", headers=phone["read"])
    assert phones.listed(conn, 0)[0].last_used_at >= before + 1000
    conn.close()


def test_a_phone_stays_signed_in_when_the_server_starts_again(app, tmp_path):
    phone = sign_in(app)
    with TestClient(create_app(tmp_path / "db" / "m.db"), base_url=LAN) as again:
        assert again.get("/v1/projects").status_code == 401
        assert again.get("/v1/projects", headers=phone["read"]).status_code == 200


def test_ending_a_phone_stops_its_open_event_stream(app):
    phone, conn, computer = sign_in(app), database(app), bound_socket()
    port = computer.getsockname()[1]
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    conn.commit()
    with serve(TwoSided(app), sock=computer, more=(phone_socket(port),)):
        line = http.client.HTTPConnection(PHONE_SIDE, port, timeout=20)
        line.request("GET", "/v1/projects/p/events", headers={"cookie": f"moshpit_phone_{port}={phone['made'].cookie}"})
        stream = line.getresponse()
        assert stream.readline() == b": connected\n"
        app.state.bus.publish({"project_id": "p", "kind": "first"})
        assert stream.readline() + stream.readline() == b"\nevent: first\n"
        phones.end_all(conn)
        app.state.bus.publish({"project_id": "p", "kind": "second"})
        rest = b""
        # to the end, or to an event that must not come: a stream that goes on fails, it does not hang
        while b"second" not in rest and (part := stream.read1()):  # it raises when the server did not end it cleanly
            rest += part
        stream.close()
        line.close()
    conn.close()
    assert b"first" in rest and b"second" not in rest
