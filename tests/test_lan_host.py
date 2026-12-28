"""A phone on the home network reaches moshpit through plain forwarding to the loopback port: the request carries the
computer's LAN address as its Host, no cookie and no login, and it is served like any other."""

import pytest
from fastapi import WebSocket
from fastapi.testclient import TestClient

from moshpit.api import create_app

HOST = "192.168.1.20:8797"
LAN = f"http://{HOST}"


@pytest.fixture
def lan(tmp_path):
    app = create_app(tmp_path / "m.db")

    async def socket(ws: WebSocket):
        await ws.accept()
        await ws.send_text("hello")
        await ws.close()

    app.add_api_websocket_route("/v1/lan-test-ws", socket)
    app.router.routes.insert(0, app.router.routes.pop())  # before the UI mount, which would claim the path
    with TestClient(app, headers={"Host": HOST}) as c:  # the forward connects from this computer
        yield c


def test_a_read_route_answers_a_lan_host_with_no_cookie(lan):
    r = lan.get("/v1/projects")
    assert r.status_code == 200, r.text
    assert r.json() == {"items": []}


def test_a_write_route_answers_a_lan_host_with_no_cookie_and_the_lan_origin(lan):
    r = lan.post("/v1/projects", json={"name": ""}, headers={"Origin": LAN})
    assert r.status_code == 422, r.text  # the route ran and judged the body; it was not refused at the door


def test_a_write_route_answers_a_lan_host_with_no_origin_at_all(lan):
    r = lan.post("/v1/projects", json={"name": ""})
    assert r.status_code == 422, r.text


def test_the_health_probe_answers_a_lan_host(lan):
    assert lan.get("/v1/health").status_code == 200


def test_a_websocket_from_a_lan_host_is_accepted(lan):
    # the full URL: the test client's websocket ignores base_url
    with lan.websocket_connect("ws://127.0.0.1:8797/v1/lan-test-ws", headers={"Host": HOST, "Origin": LAN}) as ws:
        assert ws.receive_text() == "hello"


def test_a_lan_host_is_served_and_refuses_another_pages_origin(lan):
    r = lan.post("/v1/projects", json={"name": ""}, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "FOREIGN_ORIGIN", r.text
