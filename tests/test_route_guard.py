"""Every route of the app has a class (spec 4.3): `human` (session token), `mcp` (the MCP bearer) or `public` (the
static UI and `GET /v1/session`). A route without a class fails here, and every non-public route answers 401 with
no token."""

import re

import pytest
from fastapi.testclient import TestClient
from starlette.routing import Mount

from moshpit.api import create_app
from moshpit.session import HUMAN, MCP, PUBLIC

BASE = "http://127.0.0.1:8765"


def walk(routes, prefix=""):
    """(methods, path, route) of every leaf route, through included routers and mounts."""
    for r in routes:
        path = prefix + getattr(r, "path", "")
        if isinstance(r, Mount):
            yield (), path or "/", r
        elif hasattr(r, "original_router"):  # include_router: the routes of the included router, under its prefix
            yield from walk(r.original_router.routes, prefix + (r.include_context.prefix or ""))
        elif hasattr(r, "routes") and not hasattr(r, "methods"):
            yield from walk(r.routes, path)
        else:
            yield tuple(sorted(m for m in (getattr(r, "methods", None) or ()) if m not in ("HEAD", "OPTIONS"))), path, r


def classify(methods, path, route):
    """The class a route is listed under, or None when it is listed nowhere. This is the list: a new route outside
    these rules fails test_every_route_has_a_class until it is classed here and in moshpit.session."""
    if isinstance(route, Mount):
        return PUBLIC if route.name == "ui" and path == "/" else None  # the built UI, mounted last
    if path == "/mcp":
        return MCP
    if methods == ("GET",) and path == "/v1/session":
        return PUBLIC
    if path.startswith("/v1/"):
        return HUMAN
    return None


@pytest.fixture
def app(tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>moshpit</html>")
    return create_app(tmp_path / "data" / "m.db", ui_dist=dist)


def unclassed(app):
    return [f"{','.join(m) or '*'} {p}" for m, p, r in walk(app.router.routes) if classify(m, p, r) is None]


def test_every_route_has_a_class(app):
    assert unclassed(app) == []


def test_a_new_route_without_a_class_is_found(app):
    @app.get("/health2")
    def health2():
        return {}
    assert unclassed(app) == ["GET /health2"]


def test_the_classes_cover_a_real_number_of_routes(app):
    routes = list(walk(app.router.routes))
    counts = {c: sum(1 for m, p, r in routes if classify(m, p, r) == c) for c in (HUMAN, MCP, PUBLIC)}
    assert counts[HUMAN] > 100 and counts[MCP] == 1 and counts[PUBLIC] == 2


def test_every_non_public_route_answers_401_without_a_token(app):
    c = TestClient(app, base_url=BASE, anonymous=True)
    checked = 0
    for methods, path, route in walk(app.router.routes):
        cls = classify(methods, path, route)
        if cls == PUBLIC:
            continue
        url = re.sub(r"\{[^}]+\}", "x", path)
        for m in methods:
            r = c.request(m, url, json={} if m not in ("GET", "DELETE") else None)
            assert r.status_code == 401, f"{m} {url} ({cls}) answered {r.status_code} without a token"
            checked += 1
    assert checked > 100


def test_public_routes_answer_without_a_token(app):
    c = TestClient(app, base_url=BASE, anonymous=True)
    assert c.get("/").status_code == 200
    assert c.get("/v1/session").status_code == 200


def test_an_unclassed_api_route_is_protected_anyway(app):
    """Default deny: a route added outside /v1 is not served as a static asset."""
    @app.get("/health2")
    def health2():
        return {"ok": True}
    c = TestClient(app, base_url=BASE, anonymous=True)
    assert c.get("/health2").status_code == 401
    assert c.get("/some/static/looking/path").status_code == 200  # the SPA fallback is still public


def test_an_unknown_v1_path_is_protected_not_public(app):
    """Everything under /v1 is human, also a path no route serves: removing that rule would make it public."""
    c = TestClient(app, base_url=BASE, anonymous=True)
    for method in ("GET", "HEAD"):
        assert c.request(method, "/v1/does-not-exist").status_code == 401, method
    assert c.get("/v1").status_code == 401


def test_a_route_that_cannot_say_if_it_matches_is_an_api_route(tmp_path):
    """Default deny: when a route raises while matching, the path is not served as a static file."""
    from starlette.responses import PlainTextResponse

    from moshpit.session import Session, SessionGate

    class Broken:
        def matches(self, scope):
            raise RuntimeError("cannot say")

    async def static(scope, receive, send):
        await PlainTextResponse("static file")(scope, receive, send)

    gate = SessionGate(static, Session(tmp_path), router=type("R", (), {"routes": [Broken()]})())
    c = TestClient(gate, base_url=BASE)
    assert c.get("/looks/static").status_code == 401
    assert SessionGate(static, Session(tmp_path), router=type("R", (), {"routes": []})())._api_route({}) is False
