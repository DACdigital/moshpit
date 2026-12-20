"""The human session token (spec 4.2): the token file, the one-time login URL, the cookie, the Origin check."""

import io
import stat
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from moshpit import cli
from moshpit.api import create_app

BASE = "http://127.0.0.1:8765"


def anon(app):
    """A client with no login: the test client fixture in conftest logs in unless `anonymous=True`."""
    return TestClient(app, base_url=BASE, anonymous=True)


def code_of(url: str) -> str:
    return parse_qs(urlparse(url).query)["login"][0]


@pytest.fixture
def app(tmp_path):
    return create_app(tmp_path / "data" / "m.db")


def test_the_token_file_is_random_private_and_rotated_on_every_start(tmp_path):
    db = tmp_path / "data" / "m.db"
    create_app(db)
    f = tmp_path / "data" / "session.token"
    first = f.read_text().strip()
    assert len(first) >= 32 and stat.S_IMODE(f.stat().st_mode) == 0o600
    create_app(db)
    assert f.read_text().strip() != first


def test_no_route_answers_without_the_token(app):
    c = anon(app)
    for method, path in (("get", "/v1/projects"), ("post", "/v1/projects"), ("get", "/v1/health"),
                         ("get", "/v1/projects/x/events"), ("put", "/v1/projects/x/anything"),
                         ("delete", "/v1/projects/x")):
        r = getattr(c, method)(path)
        assert r.status_code == 401, (method, path, r.status_code)
        assert r.json()["error"]["code"] == "SESSION_REQUIRED"


def test_the_static_ui_and_the_session_probe_are_public(tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>moshpit</html>")
    (dist / "app.js").write_text("x")
    c = anon(create_app(tmp_path / "m.db", ui_dist=dist))
    assert c.get("/").status_code == 200 and c.get("/app.js").status_code == 200
    r = c.get("/v1/session")
    assert r.status_code == 200 and r.json() == {"authenticated": False}


def test_the_login_url_works_once_and_sets_a_strict_http_only_cookie(app):
    url = app.state.session.new_login_url(BASE)
    c = anon(app)
    r = c.get(urlparse(url).path + "?" + urlparse(url).query, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie.replace("Strict", "strict") and "Path=/" in cookie
    assert c.get("/v1/session").json() == {"authenticated": True}
    assert c.get("/v1/projects").status_code == 200  # the cookie is the session: a reload keeps it
    again = anon(app).get("/v1/session?login=" + code_of(url), follow_redirects=False)
    assert again.status_code == 401  # a used code is dead


def test_a_login_url_expires_after_ten_minutes(app, monkeypatch):
    url = app.state.session.new_login_url(BASE)
    clock = app.state.session
    real = clock.now
    monkeypatch.setattr(clock, "now", lambda: real() + 601)
    r = anon(app).get("/v1/session?login=" + code_of(url), follow_redirects=False)
    assert r.status_code == 401
    fresh = app.state.session.new_login_url(BASE)
    monkeypatch.setattr(clock, "now", lambda: real() + 599)
    assert anon(app).get("/v1/session?login=" + code_of(fresh), follow_redirects=False).status_code == 303


def test_a_wrong_code_and_a_code_of_another_start_are_refused(tmp_path):
    db = tmp_path / "m.db"
    old = create_app(db)
    url = old.state.session.new_login_url(BASE)
    new = create_app(db)
    assert anon(new).get("/v1/session?login=" + code_of(url), follow_redirects=False).status_code == 401
    assert anon(new).get("/v1/session?login=nope", follow_redirects=False).status_code == 401


def test_the_bearer_header_is_a_session_too(app, tmp_path):
    token = (tmp_path / "data" / "session.token").read_text().strip()
    c = anon(app)
    assert c.get("/v1/projects", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    assert c.get("/v1/projects", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.get("/v1/projects", headers={"Authorization": token}).status_code == 401


def test_the_cookie_value_is_not_the_login_code(app):
    url = app.state.session.new_login_url(BASE)
    r = anon(app).get("/v1/session?login=" + code_of(url), follow_redirects=False)
    assert code_of(url) not in r.headers["set-cookie"]


def test_a_write_with_a_foreign_origin_is_refused_with_403(app):
    c = anon(app)
    c.get("/v1/session?login=" + code_of(app.state.session.new_login_url(BASE)))
    for origin in ("https://evil.example", "http://127.0.0.1:9999", "null"):
        r = c.post("/v1/projects", json={}, headers={"Origin": origin})
        assert r.status_code == 403 and r.json()["error"]["code"] == "FOREIGN_ORIGIN", (origin, r.text)
    ok = c.post("/v1/projects", json={}, headers={"Origin": BASE})
    assert ok.status_code not in (401, 403)  # past the gate (it is a bad request, not a refused one)
    # a cookie-authenticated write with no Origin is refused too: a browser always sends one on a write
    assert c.post("/v1/projects", json={}).status_code == 403
    # reads do not need an Origin
    assert c.get("/v1/projects").status_code == 200


def test_a_bearer_write_needs_no_origin_but_a_foreign_one_still_fails(app, tmp_path):
    token = (tmp_path / "data" / "session.token").read_text().strip()
    h = {"Authorization": f"Bearer {token}"}
    c = anon(app)
    assert c.post("/v1/projects", json={}, headers=h).status_code not in (401, 403)
    assert c.post("/v1/projects", json={}, headers={**h, "Origin": "https://evil.example"}).status_code == 403


def test_a_foreign_host_header_is_refused_even_with_a_valid_session(app):
    """DNS rebinding: a page on another name that resolves to 127.0.0.1 must not reach the API."""
    c = anon(app)
    c.get("/v1/session?login=" + code_of(app.state.session.new_login_url(BASE)))
    r = c.get("/v1/projects", headers={"Host": "evil.example:8765"})
    assert r.status_code in (401, 403)


def test_a_new_login_url_on_request_needs_a_session(app, tmp_path):
    assert anon(app).post("/v1/session/login-url", json={}).status_code == 401
    token = (tmp_path / "data" / "session.token").read_text().strip()
    r = anon(app).post("/v1/session/login-url", json={}, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200 and "login=" in r.json()["url"]


# the login URL goes to the terminal only ---------------------------------------------------------------

class Tty(io.StringIO):
    def isatty(self):
        return True


def test_the_login_url_is_printed_to_a_terminal(app):
    out = Tty()
    assert cli.print_login_url(app, BASE, out) is True
    assert "login=" in out.getvalue()


def test_the_login_url_is_never_written_to_a_stream_that_is_not_a_terminal(app):
    out = io.StringIO()  # a file or a pipe: a log may be behind it
    assert cli.print_login_url(app, BASE, out) is False
    assert "login=" not in out.getvalue() and "moshpit login" in out.getvalue()


def test_the_login_code_is_in_no_log_audit_bus_event_or_file(app, tmp_path, caplog, capsys):
    caplog.set_level("DEBUG")
    out = Tty()
    cli.print_login_url(app, BASE, out)
    code = code_of(next(w for w in out.getvalue().split() if "login=" in w))
    c = anon(app)
    c.get("/v1/session?login=" + code)
    c.get("/v1/projects")
    # the test client's own httpx log is the caller's side of the request, not moshpit's: moshpit logs nothing of it
    mine = [r.getMessage() for r in caplog.records if not r.name.startswith(("httpx", "httpcore", "asyncio"))]
    assert not any(code in m for m in mine), mine
    cap = capsys.readouterr()
    assert code not in cap.out + cap.err
    for f in (tmp_path / "data").rglob("*"):
        if f.is_file():
            assert code.encode() not in f.read_bytes(), f
    assert not any(code in str(e) for e in app.state.bus.__dict__.values())


def test_serve_prints_the_url_to_the_terminal_and_keeps_it_out_of_the_access_log(tmp_path, monkeypatch):
    import sys

    import uvicorn
    seen = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(app=app, **kw))
    out = Tty()
    monkeypatch.setattr(sys, "stderr", out)
    assert cli.main(["serve", "--port", "8123", "--db", str(tmp_path / "data" / "m.db")]) == 0
    assert seen["access_log"] is False  # the request line of the login carries the code
    assert "http://127.0.0.1:8123/v1/session?login=" in out.getvalue()


# agents never get the token ------------------------------------------------------------------------

def test_the_token_files_are_on_every_agent_deny_read_list(tmp_path, repo):
    from moshpit import db
    from moshpit.runs.manager import deny_read
    data = tmp_path / "data"
    data.mkdir()
    db.init_db(data / "m.db")
    c = db.connect(data / "m.db")
    c.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', ?, 'p', ?, ?)",
              (db.new_uid(), str(repo), db.now()))
    out = deny_read(c, {"id": "p", "repo_path": str(repo)}, data)
    assert str((data / "session.token").resolve()) in out and str((data / "mcp.token").resolve()) in out


def test_a_file_deny_rule_blocks_the_file_not_only_what_is_below_it(tmp_path):
    from moshpit.workers.claude import sandbox_settings
    f = tmp_path / "session.token"
    f.write_text("x")
    _, settings = sandbox_settings((str(f),))
    assert f"Read(/{f})" in settings


def test_the_session_token_is_in_no_env_of_a_project_command(app, tmp_path, monkeypatch):
    from moshpit import sandbox
    token = (tmp_path / "data" / "session.token").read_text().strip()
    wt = tmp_path / "wt"
    wt.mkdir()
    sandbox.protect(tmp_path / "data")
    try:
        r = sandbox.run_project_command(f"env; cat '{tmp_path}/data/session.token' 2>&1; true", kind="test", cwd=wt,
                                        timeout=30, data_dir=tmp_path / "data")
    finally:
        sandbox._protected.clear()
    assert token not in r.output
