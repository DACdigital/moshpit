"""A port forward or a proxy on this computer ends at the loopback address. A request that came through one for the
network carries the computer's network address as its Host. It is refused: a phone signs in on the phone address. A
forward that is opened as 127.0.0.1 or localhost at its other end, such as an SSH forward, goes on working."""

import pytest
from fastapi.testclient import TestClient

from moshpit.api import create_app

HOST = "192.168.1.20:8797"
LAN = f"http://{HOST}"


@pytest.fixture
def app(tmp_path):
    return create_app(tmp_path / "m.db")


@pytest.mark.parametrize("host", [HOST, "192.168.1.20", "8.8.8.8:8797", "0.0.0.0:8797", "[fd00::1]:8797"])
@pytest.mark.parametrize(("method", "path"), [("GET", "/v1/projects"), ("POST", "/v1/projects"), ("GET", "/v1/health"),
                                              ("GET", "/"), ("POST", "/v1/phone/sign-in"), ("POST", "/mcp")])
def test_a_network_host_on_the_computers_side_is_refused(app, host, method, path):
    with TestClient(app, headers={"Host": host}) as c:  # the forward connects from this computer
        r = c.request(method, path)
    assert r.status_code == 403 and r.json()["error"]["code"] == "FOREIGN_HOST"
    assert "moshpit serve --phone" in r.json()["error"]["message"]


@pytest.mark.parametrize("host", ["127.0.0.1:9000", "localhost:9000", "[::1]:9000", "127.0.0.1"])
def test_a_forward_opened_as_a_loopback_address_is_served(app, host):
    with TestClient(app, headers={"Host": host, "Origin": f"http://{host}"}) as c:
        assert c.get("/v1/projects").status_code == 200
        assert c.post("/v1/projects", json={"name": ""}).status_code == 422  # the route ran and judged the body
