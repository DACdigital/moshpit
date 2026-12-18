"""Project seats (label, po, tech_lead, delivery) read from integrations.yaml: defaults, configured holders,
every invalid case fails closed through config_error and the run start, and the REST and MCP views agree."""

import asyncio

import pytest
import yaml
from fastapi.testclient import TestClient

from moshpit import seats
from moshpit.api import create_app
from moshpit.integrations.config import ConfigError
from moshpit.runs import manager as manager_mod
from moshpit.runs.manager import RunError, RunManager
from tests.fakes import FakeSDK
from tests.run_env import Env, FakeGate, OkAdapter
from tests.test_control_mcp import Mcp
from tests.flow_env import make_api

END = "Fix integrations.yaml and start again."


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    monkeypatch.setenv("MOSHPIT_ACTOR", "FAKE-owner")
    e = Env(tmp_path, repo, monkeypatch)
    e.data = tmp_path / "data"
    e.data.mkdir(exist_ok=True)
    yield e
    e.close()


def write(env, doc):
    (env.data / "integrations.yaml").write_text(yaml.safe_dump({"demo": {"seats": doc}}))


def resolved(env):
    return seats.for_project(env.conn, env.data, "demo")


def holder(kind=None, name=None, role=None, source="configured"):
    return {"kind": kind, "name": name, "role": role, "source": source}


# defaults (AC1) --------------------------------------------------------------------------------------------

def test_no_seats_section_gives_the_four_defaults(env):
    assert resolved(env) == {
        "label": holder(source="default"),
        "po": holder("human", "FAKE-owner", source="default"),
        "tech_lead": holder("agent", role="lead", source="default"),
        "delivery": holder("moshpit", source="default"),
    }


def test_po_default_is_the_neutral_actor_when_the_env_is_personal_or_unset(env, monkeypatch):
    monkeypatch.setenv("MOSHPIT_ACTOR", "Some Person")
    assert resolved(env)["po"]["name"] == "po"
    monkeypatch.delenv("MOSHPIT_ACTOR")
    assert resolved(env)["po"]["name"] == "po"


def test_a_missing_seat_takes_its_default_next_to_a_configured_one(env):
    write(env, {"label": {"kind": "external", "name": "FAKE Acme GmbH"}})
    out = resolved(env)
    assert out["label"] == holder("external", "FAKE Acme GmbH")
    assert out["po"]["source"] == "default" and out["tech_lead"]["source"] == "default"


# configured (AC2) ------------------------------------------------------------------------------------------

def test_a_valid_section_is_returned_as_configured(env):
    write(env, {"label": {"kind": "external", "name": "FAKE Acme GmbH"}, "po": {"kind": "human", "name": "FAKE Pat"},
                "tech_lead": {"kind": "agent", "role": "lead"}, "delivery": {"kind": "moshpit"}})
    assert resolved(env) == {
        "label": holder("external", "FAKE Acme GmbH"),
        "po": holder("human", "FAKE Pat"),
        "tech_lead": holder("agent", role="lead"),
        "delivery": holder("moshpit"),
    }


def test_label_and_tech_lead_may_be_a_human(env):
    write(env, {"label": {"kind": "human", "name": "FAKE Owner"}, "tech_lead": {"kind": "human", "name": "FAKE Tess"}})
    out = resolved(env)
    assert out["label"] == holder("human", "FAKE Owner") and out["tech_lead"] == holder("human", "FAKE Tess")


def test_a_human_tech_lead_does_not_need_to_match_lead_role(env):
    env.conn.execute("UPDATE project SET lead_role = 'po' WHERE id = 'demo'")
    env.conn.commit()
    write(env, {"tech_lead": {"kind": "human", "name": "FAKE Tess"}})
    assert resolved(env)["tech_lead"]["kind"] == "human"


def test_a_null_or_empty_section_is_the_defaults(env):
    (env.data / "integrations.yaml").write_text("demo:\n  seats:\n")
    assert resolved(env)["po"]["source"] == "default"


# invalid (AC3) ---------------------------------------------------------------------------------------------

LONG = "x" * 81
BAD = [
    ("label_agent", {"label": {"kind": "agent", "role": "lead"}}),
    ("label_moshpit", {"label": {"kind": "moshpit"}}),
    ("po_agent", {"po": {"kind": "agent", "role": "lead"}}),
    ("po_external", {"po": {"kind": "external", "name": "FAKE Co"}}),
    ("po_moshpit", {"po": {"kind": "moshpit"}}),
    ("tech_lead_external", {"tech_lead": {"kind": "external", "name": "FAKE Co"}}),
    ("tech_lead_moshpit", {"tech_lead": {"kind": "moshpit"}}),
    ("delivery_human", {"delivery": {"kind": "human", "name": "FAKE Pat"}}),
    ("delivery_agent", {"delivery": {"kind": "agent", "role": "lead"}}),
    ("unknown_kind", {"po": {"kind": "robot", "name": "FAKE"}}),
    ("no_kind", {"po": {"name": "FAKE Pat"}}),
    ("unknown_seat", {"boss": {"kind": "human", "name": "FAKE"}}),
    ("unknown_key", {"po": {"kind": "human", "name": "FAKE", "role": "lead"}}),
    ("moshpit_with_name", {"delivery": {"kind": "moshpit", "name": "FAKE"}}),
    ("seats_not_a_mapping", ["po"]),
    ("holder_not_a_mapping", {"po": "FAKE Pat"}),
    ("unknown_role", {"tech_lead": {"kind": "agent", "role": "no-such-role"}}),
    ("empty_name", {"po": {"kind": "human", "name": ""}}),
    ("blank_name", {"label": {"kind": "external", "name": "   "}}),
    ("missing_name", {"po": {"kind": "human"}}),
    ("name_not_text", {"po": {"kind": "human", "name": 5}}),
    ("long_name", {"po": {"kind": "human", "name": LONG}}),
    ("long_external_name", {"label": {"kind": "external", "name": LONG}}),
    ("missing_role", {"tech_lead": {"kind": "agent"}}),
    ("configured_tech_lead_disagrees", {"tech_lead": {"kind": "agent", "role": "reviewer"}}),
]


@pytest.mark.parametrize("doc", [d for _, d in BAD], ids=[n for n, _ in BAD])
def test_each_invalid_section_is_a_config_error(env, doc):
    write(env, doc)
    with pytest.raises(ConfigError) as e:
        resolved(env)
    assert "demo.seats" in str(e.value) and "FAKE" not in str(e.value)  # names the place, never a value


def test_the_name_limit_is_80_characters(env):
    write(env, {"po": {"kind": "human", "name": "x" * 80}})
    assert resolved(env)["po"]["name"] == "x" * 80


def test_the_default_tech_lead_must_match_lead_role(env):
    env.conn.execute("UPDATE project SET lead_role = 'reviewer' WHERE id = 'demo'")
    env.conn.commit()
    with pytest.raises(ConfigError, match="tech_lead seat and lead_role disagree: set seats.tech_lead in integrations.yaml"):
        resolved(env)


def test_a_configured_tech_lead_must_match_lead_role(env):
    write(env, {"tech_lead": {"kind": "agent", "role": "reviewer"}})
    with pytest.raises(ConfigError, match="tech_lead seat and lead_role disagree: set seats.tech_lead in integrations.yaml"):
        resolved(env)


def test_a_configured_tech_lead_that_matches_a_moved_lead_role_is_fine(env):
    env.conn.execute("UPDATE project SET lead_role = 'reviewer' WHERE id = 'demo'")
    env.conn.commit()
    write(env, {"tech_lead": {"kind": "agent", "role": "reviewer"}})
    assert resolved(env)["tech_lead"] == holder("agent", role="reviewer")


def test_an_unreadable_file_is_a_config_error(env):
    (env.data / "integrations.yaml").write_text("demo: [\n")
    with pytest.raises(ConfigError):
        resolved(env)


# run start and config_error (AC3) --------------------------------------------------------------------------

def test_a_bad_section_shows_in_config_error_and_starts_no_run(env):
    write(env, {"po": {"kind": "agent", "role": "lead"}})
    with env.mgr._db() as c:
        msg = env.mgr.config_error(c, "demo")
    assert msg and "demo.seats.po" in msg and msg.endswith(END)
    with pytest.raises(RunError) as e:
        asyncio.run(env.mgr.start_phase_run("demo", "A-02", "analyse"))
    assert e.value.status == 422 and e.value.code == "AUTH_CONFIG" and e.value.message.endswith(END)
    assert env.q("SELECT id FROM run") == []


def test_a_disagreeing_lead_role_starts_no_run(env):
    env.conn.execute("UPDATE project SET lead_role = 'reviewer' WHERE id = 'demo'")
    env.conn.commit()
    with env.mgr._db() as c:
        assert "tech_lead seat and lead_role disagree" in env.mgr.config_error(c, "demo")
    with pytest.raises(RunError) as e:
        asyncio.run(env.mgr.start_phase_run("demo", "A-02", "analyse"))
    assert e.value.code == "AUTH_CONFIG" and "lead_role" in e.value.message
    assert env.q("SELECT id FROM run") == []


def test_a_valid_or_missing_section_has_no_config_error_and_starts(env):
    with env.mgr._db() as c:
        assert env.mgr.config_error(c, "demo") is None
    write(env, {"po": {"kind": "human", "name": "FAKE Pat"}})

    async def go():
        await env.mgr.start_phase_run("demo", "A-02", "analyse")
        await env.settle()
        await env.mgr.stop_all()

    asyncio.run(go())
    assert env.q("SELECT id FROM run")


# REST and MCP views (AC1, AC2) -----------------------------------------------------------------------------

@pytest.fixture
def api(tmp_path, repo, monkeypatch):
    monkeypatch.setenv("MOSHPIT_ACTOR", "FAKE-owner")
    monkeypatch.setattr(manager_mod, "build_server",
                        lambda tools, lead=False, role_id=None: {"type": "sdk", "name": "moshpit", "tools": tools})
    app = create_app(tmp_path / "api.db")
    app.state.runs = RunManager(app.state.db_path, app.state.bus, OkAdapter(FakeSDK()), FakeGate(),
                                tmp_path / "data", auth_check=False, idle_nudge=False)
    with TestClient(app) as c:
        assert c.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}).status_code == 201
        yield c


def write_both(tmp_path, doc):
    """The API reads the folder of its database, the run manager its own data dir; both hold the same file."""
    for d in (tmp_path, tmp_path / "data"):
        d.mkdir(exist_ok=True)
        (d / "integrations.yaml").write_text(yaml.safe_dump({"demo": {"seats": doc}}))


def test_rest_project_has_the_default_seats(api):
    p = api.get("/v1/projects/demo").json()
    assert p["seats"] == {
        "label": holder(source="default"),
        "po": holder("human", "FAKE-owner", source="default"),
        "tech_lead": holder("agent", role="lead", source="default"),
        "delivery": holder("moshpit", source="default"),
    }
    assert p["config_error"] is None
    assert set(p["seats"]["po"]) == {"kind", "name", "role", "source"}


def test_rest_project_has_the_configured_seats(api, tmp_path):
    write_both(tmp_path, {"label": {"kind": "external", "name": "FAKE Acme GmbH"}, "po": {"kind": "human", "name": "FAKE Pat"}})
    s = api.get("/v1/projects/demo").json()["seats"]
    assert s["label"] == holder("external", "FAKE Acme GmbH") and s["po"] == holder("human", "FAKE Pat")
    assert s["tech_lead"]["source"] == "default"


def test_rest_project_with_a_bad_section_keeps_seats_and_shows_config_error(api, tmp_path):
    write_both(tmp_path, {"po": {"kind": "agent", "role": "lead"}})
    p = api.get("/v1/projects/demo").json()
    assert p["config_error"] and "demo.seats.po" in p["config_error"] and p["config_error"].endswith(END)
    assert set(p["seats"]) == {"label", "po", "tech_lead", "delivery"}


def test_mcp_get_project_seats_match_rest(tmp_path, repo, monkeypatch):
    monkeypatch.setenv("MOSHPIT_ACTOR", "FAKE-owner")
    monkeypatch.delenv("MOSHPIT_MCP_TOKEN", raising=False)
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        (tmp_path / "integrations.yaml").write_text(yaml.safe_dump(
            {"demo": {"seats": {"label": {"kind": "external", "name": "FAKE Acme GmbH"}}}}))
        rest = client.get("/v1/projects/demo").json()["seats"]
        assert Mcp(f).ok("get_project", project_id="demo")["seats"] == rest
        assert rest["label"] == holder("external", "FAKE Acme GmbH")
