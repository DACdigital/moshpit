"""The session token compare is exact, the Origin check covers every write method, and no websocket gets in."""

import pytest
from fastapi import WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from moshpit.api import create_app
from moshpit.session import COOKIE
from tests.test_session_token import BASE, anon, code_of

WRITES = ("post", "put", "patch", "delete")


@pytest.fixture
def app(tmp_path):
    app = create_app(tmp_path / "data" / "m.db")

    async def dummy():
        return {"ok": True}

    async def socket(ws: WebSocket):
        await ws.accept()
        await ws.send_text("hello")
        await ws.close()

    app.add_api_route("/v1/dummy", dummy, methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    app.add_api_websocket_route("/v1/dummy/ws", socket)
    app.add_api_websocket_route("/ws-outside-v1", socket)
    # A built UI mounts a catch-all at the end of create_app: the test routes must come before it (CI builds the UI).
    added = [app.router.routes.pop() for _ in range(3)]
    app.router.routes[0:0] = reversed(added)
    return app


@pytest.fixture
def token(app):
    return app.state.session.token


def bad_values(token):
    return {"a prefix": token[:-1], "a short prefix": token[:8], "extra bytes": token + "x", "empty": "",
            "another token": "x" * len(token), "case changed": token.swapcase(), "padded": f" {token}x "}


def test_a_bearer_that_is_not_exactly_the_token_is_refused(app, token):
    c = anon(app)
    assert c.get("/v1/dummy", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    for what, value in bad_values(token).items():
        r = c.get("/v1/dummy", headers={"Authorization": f"Bearer {value}"})
        assert r.status_code == 401, what
    assert c.get("/v1/dummy", headers={"Authorization": "Bearer "}).status_code == 401  # an empty Bearer
    assert c.get("/v1/dummy", headers={"Authorization": "Bearer"}).status_code == 401
    assert c.get("/v1/dummy", headers={"Authorization": f"Basic {token}"}).status_code == 401


def test_a_cookie_that_is_not_exactly_the_token_is_refused(app, token):
    c = anon(app)
    assert c.get("/v1/dummy", headers={"Cookie": f"{COOKIE}={token}"}).status_code == 200
    for what, value in bad_values(token).items():
        r = c.get("/v1/dummy", headers={"Cookie": f"{COOKIE}={value}"})
        assert r.status_code == 401, what
    assert c.get("/v1/dummy", headers={"Cookie": f"{COOKIE}="}).status_code == 401
    assert c.get("/v1/dummy", headers={"Cookie": f"other={token}"}).status_code == 401  # the right value, the wrong name
    assert c.get("/v1/dummy", headers={"Cookie": f"{COOKIE}=wrong"}).status_code == 401
    assert c.get("/v1/dummy", headers={"Cookie": f"{COOKIE}={token}extra"}).status_code == 401


def test_the_login_code_is_not_accepted_as_a_bearer_or_a_cookie(app):
    code = code_of(app.state.session.new_login_url(BASE))
    c = anon(app)
    assert c.get("/v1/dummy", headers={"Authorization": f"Bearer {code}"}).status_code == 401
    assert c.get("/v1/dummy", headers={"Cookie": f"{COOKIE}={code}"}).status_code == 401


def test_a_login_code_is_compared_in_constant_time_against_every_stored_code(app, monkeypatch):
    from moshpit import session
    s = app.state.session
    codes = [code_of(s.new_login_url(BASE)) for _ in range(3)]
    seen = []
    real = session.hmac.compare_digest
    monkeypatch.setattr(session.hmac, "compare_digest", lambda a, b: seen.append((a, b)) or real(a, b))
    assert s.redeem("not-a-code") is False
    assert len(seen) == 3  # no early exit, and no dict lookup that leaks which prefix matched
    seen.clear()
    assert s.redeem(codes[1]) is True and len(seen) == 3
    assert s.redeem(codes[1]) is False  # once
    assert s.redeem(codes[0][:-1]) is False and s.redeem(codes[0] + "x") is False and s.redeem("") is False
    assert s.redeem("\u00e9" * 5) is False  # a non-ASCII value is refused, not a crash
    assert s.redeem(codes[0]) is True and s.redeem(codes[2]) is True


def logged_in(app) -> TestClient:
    c = anon(app)
    assert c.get("/v1/session?login=" + code_of(app.state.session.new_login_url(BASE)), follow_redirects=False
                 ).status_code == 303
    return c


@pytest.mark.parametrize("method", WRITES)
def test_the_origin_check_covers_every_write_method(app, token, method):
    c = logged_in(app)
    call = getattr(c, method)
    for origin in ("https://evil.example", "http://127.0.0.1:9999", "null"):
        r = call("/v1/dummy", headers={"Origin": origin})
        assert r.status_code == 403 and r.json()["error"]["code"] == "FOREIGN_ORIGIN", (method, origin)
    assert call("/v1/dummy").status_code == 403  # a cookie write without any Origin
    assert call("/v1/dummy", headers={"Origin": BASE}).status_code == 200
    h = {"Authorization": f"Bearer {token}"}
    assert call("/v1/dummy", headers={**h, "Origin": "https://evil.example"}).status_code == 403
    assert anon(app).request(method, "/v1/dummy", headers=h).status_code == 200  # a bearer needs no Origin


@pytest.mark.parametrize("method", WRITES)
def test_a_write_without_a_session_is_refused_before_anything_else(app, method):
    assert anon(app).request(method, "/v1/dummy", headers={"Origin": BASE}).status_code == 401


@pytest.mark.parametrize("path", ["/v1/dummy/ws", "/ws-outside-v1"])
def test_no_websocket_gets_in_with_or_without_a_session(app, token, path):
    attempts = [{}, {"Cookie": f"{COOKIE}=wrong"}, {"Origin": "https://evil.example"}]
    c = anon(app)  # no `with`: the app's lifespan (the MCP manager) runs once per app
    for headers in attempts:
        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect(path, headers=headers) as ws:
                ws.receive_text()
    with pytest.raises(WebSocketDisconnect):  # even a valid session: websockets are not served
        with c.websocket_connect(path, headers={"Cookie": f"{COOKIE}={token}", "Origin": BASE}) as ws:
            ws.receive_text()


def test_the_gate_itself_never_hands_a_websocket_to_the_app(tmp_path):
    """The gate alone, with nothing else in front of it: a websocket with a valid session is closed (1008)."""
    import asyncio

    from moshpit.session import Session, SessionGate
    session = Session(tmp_path)
    reached, sent = [], []

    async def inner(scope, receive, send):
        reached.append(scope["path"])

    async def run(headers):
        scope = {"type": "websocket", "path": "/v1/anything", "headers": [(k.encode(), v.encode()) for k, v in headers]}
        await SessionGate(inner, session)(scope, None, lambda m: _collect(sent, m))

    async def _collect(box, m):
        box.append(m)

    good = [("host", "127.0.0.1:8765"), ("cookie", f"{COOKIE}={session.token}"), ("origin", BASE)]
    asyncio.run(run(good))
    asyncio.run(run([("host", "127.0.0.1:8765")]))
    assert reached == [] and [m["code"] for m in sent] == [1008, 1008]
