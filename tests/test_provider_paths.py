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
    write(tmp_path, {"demo": {"auth": {"mode": "api_key", "key_env": "PRODUCT_KEY"}}})
    mode, extra = models.auth(tmp_path, "demo", {"PRODUCT_KEY": KEY})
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
    ({"mode": "api_key", "key_env": "MISSING_VAR"}, "MISSING_VAR"),
])
def test_bad_auth_config_is_refused_with_a_clear_message(tmp_path, auth, msg):
    write(tmp_path, {"demo": {"auth": auth}})
    with pytest.raises(ConfigError) as e:
        models.auth(tmp_path, "demo", {})
    assert msg in str(e.value) and str(tmp_path) not in str(e.value)


def test_key_value_is_in_no_error_log_or_database_row(tmp_path, repo, monkeypatch, caplog):
    from fastapi.testclient import TestClient
    from moshpit.api import create_app
    monkeypatch.setenv("PRODUCT_KEY", KEY)
    write(tmp_path, {"demo": {"auth": {"mode": "api_key", "key_env": "PRODUCT_KEY"}}})
    caplog.set_level(logging.DEBUG)
    with TestClient(create_app(tmp_path / "api.db")) as c:
        assert c.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}).status_code == 201
        models.auth(tmp_path, "demo")  # reads the real environment
        write(tmp_path, {"demo": {"auth": {"mode": "api_key", "key_env": "OTHER_VAR"}}})
        with pytest.raises(ConfigError) as e:
            models.auth(tmp_path, "demo")
        assert KEY not in str(e.value) and KEY not in caplog.text
        reply = c.get("/v1/projects/demo")
        assert KEY not in reply.text
    db = sqlite3.connect(tmp_path / "api.db")  # every table, the audit log included
    assert KEY not in "\n".join(db.iterdump())
    db.close()
