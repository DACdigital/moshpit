"""The provider is a config change: the seat, an API key per project, or a local model. One path each."""

import asyncio
import logging
import sqlite3

import pytest
import yaml

from moshpit import models
from moshpit.integrations.config import ConfigError
from moshpit.workers.base import Seat
from moshpit.workers.claude import ClaudeAdapter
from tests.fakes import FakeSDK
from tests.test_claude_adapter import collect, spec

KEY = "product-key-value-12345"


def write(data_dir, doc):
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "integrations.yaml").write_text(yaml.safe_dump(doc))


def start_options(tmp_path, **kw):
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        h = await a.start(spec(tmp_path, **kw))
        await collect(a, h)
        await a.stop(h)

    asyncio.run(go())
    return sdk.clients[0].options.env


def test_no_auth_section_means_the_seat(tmp_path):
    write(tmp_path, {"demo": {}})
    assert models.auth(tmp_path, "demo", {}) == ("seat", {})
    assert models.auth(None, "demo", {}) == ("seat", {})


def test_seat_path_uses_the_seat_login_dir_and_no_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    env = start_options(tmp_path)
    assert env["CLAUDE_CONFIG_DIR"] == "/seat/dir" and "ANTHROPIC_API_KEY" not in env


def test_api_key_path_reads_the_key_from_the_named_env_var(tmp_path):
    write(tmp_path, {"demo": {"auth": {"mode": "api_key", "key_env": "MOSHPIT_PRODUCT_KEY"}}})
    mode, extra = models.auth(tmp_path, "demo", {"MOSHPIT_PRODUCT_KEY": KEY})
    assert mode == "api_key" and extra == {"ANTHROPIC_API_KEY": KEY}
    env = start_options(tmp_path, env=extra, seat=Seat("u1", None, "api_key"))
    assert env["ANTHROPIC_API_KEY"] == KEY and "CLAUDE_CONFIG_DIR" not in env


def test_local_path_points_at_the_endpoint_and_never_sends_the_seat_login(tmp_path):
    ep = models.Endpoint("box", "http://10.0.0.5:8080", "BOX_TOKEN")
    extra, warn = models.local_env(ep, "qwen", {"BOX_TOKEN": "t"})
    assert warn is None
    env = start_options(tmp_path, env=extra, seat=Seat("local:box", None, "none"))
    assert env["ANTHROPIC_BASE_URL"] == "http://10.0.0.5:8080" and env["ANTHROPIC_AUTH_TOKEN"] == "t"
    assert "CLAUDE_CONFIG_DIR" not in env


@pytest.mark.parametrize("auth, msg", [
    ({"mode": "api_key"}, "key_env"),
    ({"mode": "oauth"}, "mode"),
    ({"mode": "api_key", "key_env": "lower case!"}, "key_env"),
    ({"mode": "api_key", "key_env": "MOSHPIT_PRODUCT_MISSING_VAR"}, "MOSHPIT_PRODUCT_MISSING_VAR"),
    ({"mode": "api_key", "key_env": "HOME"}, "key_env"),
    ({"mode": "api_key", "key_env": "AWS_SECRET_ACCESS_KEY"}, "key_env"),
])
def test_bad_auth_config_is_refused_with_a_clear_message(tmp_path, auth, msg):
    write(tmp_path, {"demo": {"auth": auth}})
    with pytest.raises(ConfigError) as e:
        models.auth(tmp_path, "demo", {"HOME": KEY, "AWS_SECRET_ACCESS_KEY": KEY})
    assert msg in str(e.value) and str(tmp_path) not in str(e.value) and KEY not in str(e.value)


@pytest.mark.parametrize("auth", ["api_key", "", [], ["seat"], 5, {}, {"key_env": "MOSHPIT_PRODUCT_KEY"}, {"mode": None},
                                   {"mode": ""}, {"mode": "Seat"}, {"mode": ["seat"]}])
def test_a_misconfigured_auth_section_fails_closed_naming_the_field(tmp_path, auth):
    write(tmp_path, {"demo": {"auth": auth}})
    with pytest.raises(ConfigError) as e:
        models.auth(tmp_path, "demo", {"MOSHPIT_PRODUCT_KEY": KEY})
    assert "demo.auth" in str(e.value) and KEY not in str(e.value)


def test_only_a_missing_auth_section_means_the_seat(tmp_path):
    write(tmp_path, {"demo": {"auth": {"mode": "seat"}}})
    assert models.auth(tmp_path, "demo", {}) == ("seat", {})
    write(tmp_path, {"demo": {"other": 1}})
    assert models.auth(tmp_path, "demo", {}) == ("seat", {})


@pytest.mark.parametrize("name", ["MOSHPIT_PRODUCT_KEY", "MOSHPIT_PRODUCT_ACME_2"])
def test_key_env_with_the_product_prefix_is_accepted(tmp_path, name):
    write(tmp_path, {"demo": {"auth": {"mode": "api_key", "key_env": name}}})
    assert models.auth(tmp_path, "demo", {name: KEY})[0] == "api_key"


@pytest.mark.parametrize("value", ["", "   ", "\t\n"])
def test_an_empty_or_blank_key_value_is_refused_naming_only_the_variable(tmp_path, value):
    write(tmp_path, {"demo": {"auth": {"mode": "api_key", "key_env": "MOSHPIT_PRODUCT_KEY"}}})
    with pytest.raises(ConfigError) as e:
        models.auth(tmp_path, "demo", {"MOSHPIT_PRODUCT_KEY": value})
    assert "MOSHPIT_PRODUCT_KEY" in str(e.value)


def test_the_key_has_a_redacting_repr_but_still_works_as_a_string(tmp_path):
    write(tmp_path, {"demo": {"auth": {"mode": "api_key", "key_env": "MOSHPIT_PRODUCT_KEY"}}})
    _, extra = models.auth(tmp_path, "demo", {"MOSHPIT_PRODUCT_KEY": KEY})
    assert KEY not in repr(extra) and KEY not in repr(extra["ANTHROPIC_API_KEY"])
    s = spec(tmp_path, env=extra, seat=Seat("u1", None, "api_key"))
    assert KEY not in repr(s) and KEY not in str([s])
    assert extra["ANTHROPIC_API_KEY"] == KEY and isinstance(extra["ANTHROPIC_API_KEY"], str)


def test_key_value_is_in_no_log_database_row_or_repr(tmp_path, repo, monkeypatch, caplog):
    from fastapi.testclient import TestClient
    from moshpit.api import create_app
    monkeypatch.setenv("MOSHPIT_PRODUCT_KEY", KEY)
    write(tmp_path, {"demo": {"auth": {"mode": "api_key", "key_env": "MOSHPIT_PRODUCT_KEY"}}})
    caplog.set_level(logging.DEBUG)
    seen = []
    with TestClient(create_app(tmp_path / "db" / "api.db")) as c:
        assert c.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}).status_code == 201
        mode, extra = models.auth(tmp_path, "demo")  # success path: reads the real environment
        assert extra["ANTHROPIC_API_KEY"] == KEY  # the code path really read the key
        s = spec(tmp_path, env=extra, seat=Seat("u1", None, "api_key"))
        seen += [repr(extra), str(mode), repr(s), repr(s.env), str(s.seat)]
        write(tmp_path, {"demo": {"auth": {"mode": "api_key", "key_env": "MOSHPIT_OTHER"}}})
        with pytest.raises(ConfigError) as e:  # error path
            models.auth(tmp_path, "demo")
        seen.append(str(e.value))
        monkeypatch.setenv("MOSHPIT_OTHER", "  ")
        with pytest.raises(ConfigError) as e:
            models.auth(tmp_path, "demo")
        seen.append(str(e.value))
        seen.append(c.get("/v1/projects/demo").text)
    write(tmp_path, {"demo": {"auth": {"mode": "api_key", "key_env": "MOSHPIT_PRODUCT_KEY"}}})
    env = start_options(tmp_path, env=extra, seat=Seat("u1", None, "api_key"))  # its own loop: after the client
    assert env["ANTHROPIC_API_KEY"] == KEY
    db = sqlite3.connect(tmp_path / "db" / "api.db")  # every table, the audit log included
    seen.append("\n".join(db.iterdump()))
    db.close()
    seen.append(caplog.text)
    assert len(seen) >= 8
    for text in seen:
        assert KEY not in text


@pytest.mark.parametrize("name", ["MOSHPIT_MCP_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
                                  "CLAUDE_CODE_OAUTH_TOKEN", "MOSHPIT_", "MOSHPIT_PRODUCT", "HOME"])
def test_key_env_must_start_with_moshpit_product(tmp_path, name):
    write(tmp_path, {"demo": {"auth": {"mode": "api_key", "key_env": name}}})
    with pytest.raises(ConfigError) as e:
        models.auth(tmp_path, "demo", {name: KEY})
    assert "MOSHPIT_PRODUCT_" in str(e.value) and KEY not in str(e.value)
