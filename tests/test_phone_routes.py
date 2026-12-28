"""Signing a phone in over HTTP: the code on the computer, the sign-in on the phone, the list and ending."""

import logging
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from moshpit import phones
from moshpit.api import create_app
from tests.phone_helpers import COMPUTER, COOKIE, LAN, database, sign_in

OWN = {"origin": COMPUTER, "sec-fetch-site": "same-origin"}
SIGN_IN = LAN + "/v1/phone/sign-in"


@pytest.fixture
def app(tmp_path):
    return create_app(tmp_path / "db" / "m.db")


@pytest.fixture
def client(app):
    with TestClient(app, base_url=COMPUTER) as c:
        app.state.phone_origin = LAN
        yield c


def _code(answer):
    return answer.status_code, answer.json()["error"]["code"]


def _new_code(client):
    got = client.post("/v1/phones/code", headers=OWN)
    assert got.status_code == 201, got.text
    return got.json()


def _tap(client, code, name="Pixel", **headers):
    client.cookies.clear()
    return client.post(SIGN_IN, json={"code": code, "name": name}, headers={"origin": LAN, **headers})


def test_from_the_code_to_a_signed_in_phone(client):
    made = _new_code(client)
    start, code = made["link"].split("/#/phone/")
    assert start == LAN
    assert made["qr"].startswith("data:image/svg+xml") and "<svg" in unquote(made["qr"])
    r = _tap(client, code)
    assert r.status_code == 201, r.text
    assert r.json()["name"] == "Pixel" and len(r.json()["key"]) >= 43
    cookie = r.headers["set-cookie"]
    assert cookie.startswith(f"{COOKIE}=")
    assert {"httponly", "samesite=strict", "path=/", "max-age=7776000"} <= {p.strip().lower() for p in cookie.split(";")}
    assert r.json()["key"] not in cookie
    # the client keeps the cookie as a browser does
    assert client.get(LAN + "/v1/phone").json()["phone"]["name"] == "Pixel"
    write = client.post(LAN + "/v1/projects", json={"name": ""}, headers={"origin": LAN, "x-moshpit-phone-key": r.json()["key"]})
    assert write.status_code == 422
    listed = client.get("/v1/phones", headers=OWN).json()
    assert listed["address"] == LAN and [p["name"] for p in listed["items"]] == ["Pixel"]
    assert set(listed["items"][0]) == {"id", "name", "signed_in_at", "last_used_at", "ends_at"}  # no hash of a secret


def test_a_code_works_once_and_a_bad_name_leaves_it(client):
    code = _new_code(client)["link"].rsplit("/", 1)[1]
    assert _code(_tap(client, code, name=" ")) == (422, "PHONE_NAME_REFUSED")
    assert _tap(client, code).status_code == 201
    assert _code(_tap(client, code)) == (403, "PHONE_CODE_REFUSED")


def test_a_code_of_the_terminal_works_on_the_running_server(app, client):
    conn = database(app)
    code = phones.new_code(conn, 4_000_000_000)
    conn.close()
    assert _tap(client, code).status_code == 201


@pytest.mark.parametrize("headers", [{"origin": "http://192.168.1.20:3000"}, {"origin": "http://evil.example"}])
def test_another_page_cannot_sign_in(client, headers):
    code = _new_code(client)["link"].rsplit("/", 1)[1]
    assert _code(_tap(client, code, **headers)) == (403, "FOREIGN_ORIGIN")
    no_origin = client.post(SIGN_IN, json={"code": code, "name": "x"})
    assert _code(no_origin) == (403, "FOREIGN_ORIGIN")


def test_a_large_sign_in_is_refused(client):
    origin = {"origin": LAN, "content-type": "application/json"}
    assert _code(client.post(SIGN_IN, content=b"x" * 1000, headers=origin)) == (413, "PHONE_SIGN_IN_TOO_LARGE")
    for length in ("9" * 5000, "-1", "1_0", "", "\u0661"):
        got = client.post(SIGN_IN, content=b"{}", headers={**origin, "content-length": length.encode()})
        assert _code(got) == (413, "PHONE_SIGN_IN_TOO_LARGE"), length
    chunked = client.post(SIGN_IN, content=b"{}", headers={**origin, "content-length": "2", "transfer-encoding": "chunked"})
    assert _code(chunked) == (413, "PHONE_SIGN_IN_TOO_LARGE")  # the chunks would win over the length


def test_the_computer_needs_no_sign_in(client):
    r = client.post("/v1/phone/sign-in", json={"code": "x", "name": "x"}, headers=OWN)
    assert _code(r) == (409, "PHONE_NOT_NEEDED")
    assert client.get("/v1/phone").json() == {"phone": None}


def test_no_code_while_no_phone_can_connect(app, client):
    assert client.get("/v1/phones", headers=OWN).json()["address"] == LAN  # of this server, not of the last one
    app.state.phone_origin = None
    assert client.get("/v1/phones", headers=OWN).json() == {"address": None, "items": []}
    r = client.post("/v1/phones/code", headers=OWN)
    assert _code(r) == (409, "PHONES_OFF") and "moshpit serve --phone" in r.json()["error"]["message"]


def test_only_moshpits_own_page_makes_codes_and_ends_phones(app, client):
    sign_in(app)
    for headers, code in (({}, "FOREIGN_ORIGIN"), ({**OWN, "host": "192.168.1.20:8765", "origin": LAN}, "FOREIGN_HOST")):
        for method, path in (("GET", "/v1/phones"), ("POST", "/v1/phones/code"), ("POST", "/v1/phones/end-all"),
                             ("POST", "/v1/phones/x/end")):
            assert _code(client.request(method, path, headers=headers)) == (403, code), path
    assert len(client.get("/v1/phones", headers=OWN).json()["items"]) == 1


def test_ending_phones_on_the_computer(app, client):
    one, two = sign_in(app), sign_in(app, "Tablet")
    ids = {p["name"]: p["id"] for p in client.get("/v1/phones", headers=OWN).json()["items"]}
    left = client.post(f"/v1/phones/{ids['Pixel']}/end", headers=OWN)
    assert [p["name"] for p in left.json()["items"]] == ["Tablet"]
    assert client.get(LAN + "/v1/phone", headers=one["read"]).status_code == 401
    assert client.get(LAN + "/v1/phone", headers=two["read"]).status_code == 200
    again = client.post(f"/v1/phones/{ids['Pixel']}/end", headers=OWN)
    assert again.status_code == 200 and len(again.json()["items"]) == 1  # two clicks are no error
    assert client.post("/v1/phones/end-all", headers=OWN).json()["items"] == []
    assert client.get(LAN + "/v1/phone", headers=two["read"]).status_code == 401


def test_a_phone_signs_itself_out(app, client):
    one, two = sign_in(app), sign_in(app, "Tablet")
    conn = database(app)
    [tablet] = [p.id for p in phones.listed(conn, 0) if p.name == "Tablet"]
    conn.close()
    # the id of another phone in the request changes nothing: a phone ends only itself
    r = client.post(LAN + f"/v1/phone/sign-out?phone_id={tablet}", json={"id": tablet, "phone_id": tablet}, headers=one["write"])
    assert r.json() == {"phone": None}  # the answer arrives, although the phone has ended when it is sent
    assert "max-age=0" in r.headers["set-cookie"].lower()
    assert client.get(LAN + "/v1/phone", headers=one["read"]).status_code == 401
    assert client.get(LAN + "/v1/phone", headers=two["read"]).status_code == 200
    assert _code(client.post("/v1/phone/sign-out", headers=OWN)) == (409, "PHONE_NOT_NEEDED")


def test_no_secret_is_logged_or_told(app, client, caplog):
    caplog.set_level(logging.DEBUG)
    code = _new_code(client)["link"].rsplit("/", 1)[1]
    good = _tap(client, code)
    bad = [_tap(client, code), _tap(client, "x" + code), client.get(LAN + "/v1/projects", headers={"cookie": f"{COOKIE}=FAKE-cookie"}),
           client.post(SIGN_IN, json={"code": [code]}, headers={"origin": LAN})]
    for secret in (code, good.json()["key"], good.cookies[COOKIE], "FAKE-cookie"):
        assert secret not in caplog.text
        assert not any(secret in r.text for r in bad)
