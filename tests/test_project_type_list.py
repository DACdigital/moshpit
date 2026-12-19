"""A project has a LIST of types (mobile and LLM at once): input forms, storage, migration, combined rules and prompts."""

import itertools
import json
import sqlite3
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from moshpit import db
from moshpit.api import create_app
from moshpit.flow import discovery
from moshpit.loader import Discovery
from moshpit.project_types import (PROJECT_TYPE_IDS, STRICTER, TYPE_RULES, as_list, combine_rules, dump_stored,
                                   has_type, parse_stored)
from moshpit.template import write_template

FIXTURES = Path(__file__).parent / "fixtures"
PAIRS = list(itertools.combinations(PROJECT_TYPE_IDS, 2))


# input forms ----------------------------------------------------------------------------------------

def test_a_single_string_becomes_a_list_of_one():
    assert as_list("ai") == ["ai"]


def test_a_list_keeps_its_order_and_drops_repeats():
    assert as_list(["mobile", "llm", "mobile"]) == ["mobile", "llm"]


@pytest.mark.parametrize("bad", ["nope", ["ai", "nope"], [], "", [""], 5, ["ai", 5]])
def test_bad_input_is_refused(bad):
    with pytest.raises(ValueError):
        as_list(bad)


def test_stored_values_read_back_as_lists():
    assert parse_stored('["mobile", "llm"]') == ["mobile", "llm"]
    assert parse_stored("ai") == ["ai"]  # a database written before the list existed
    assert parse_stored("") == ["generic"] and parse_stored(None) == ["generic"] and parse_stored("[]") == ["generic"]
    assert parse_stored("[not json") == ["generic"]
    assert parse_stored('["ai", "bogus"]') == ["ai"]  # an id this version does not know is dropped
    assert json.loads(dump_stored(["mobile", "llm"])) == ["mobile", "llm"]


def test_has_type_reads_a_string_or_a_list():
    assert has_type(["llm", "mobile"], "mobile") and has_type("mobile", "mobile") and has_type('["mobile"]', "mobile")
    assert not has_type(["llm"], "mobile") and not has_type(None, "mobile")


# combined rules -------------------------------------------------------------------------------------

def _all_questions(bank_types: list[str], role: str) -> set[str]:
    out: set[str] = set()
    for t in discovery.read_bank(None):
        if t["id"] in bank_types:
            for g in t.get(role, []):
                out.update(g["questions"])
    return out


@pytest.mark.parametrize("a,b", PAIRS)
@pytest.mark.parametrize("role", ["analyst", "architect"])
def test_a_pair_of_types_asks_the_union_of_their_questions_once(a, b, role):
    text = discovery.bank_text(None, [a, b], role)
    questions = _all_questions([a, b], role)
    assert questions
    for q in questions:
        assert text.count(q) == 1, q


def test_a_single_type_prompt_is_unchanged():
    text = discovery.bank_text(None, ["ai"], "analyst")
    assert text.startswith("Question bank for project type 'ai'")
    assert discovery.bank_text(None, "ai", "analyst") == text


def test_a_combined_prompt_names_every_type():
    text = discovery.bank_text(None, ["mobile", "llm"], "architect")
    assert "'mobile'" in text and "'llm'" in text


def test_the_stricter_value_wins_per_setting():
    rules = {"a": {"max_task_hours": 40, "mobile_required": False, "overhead_risk": 0.10},
             "b": {"max_task_hours": 16, "mobile_required": True, "overhead_risk": 0.25},
             "c": {}}
    for order in (["a", "b", "c"], ["c", "b", "a"]):
        assert combine_rules(order, rules) == {"max_task_hours": 16, "mobile_required": True, "overhead_risk": 0.25}


def test_a_setting_only_one_type_sets_is_kept():
    assert combine_rules(["a", "b"], {"a": {"max_task_hours": 20}, "b": {}}) == {"max_task_hours": 20}


def test_every_setting_a_type_may_set_has_a_direction():
    for t, settings in TYPE_RULES.items():
        assert t in PROJECT_TYPE_IDS and set(settings) <= set(STRICTER)


@pytest.mark.parametrize("other", [t for t in PROJECT_TYPE_IDS if t != "mobile"])
def test_mobile_still_requires_the_mobile_check_when_combined(other):
    assert combine_rules(["mobile"])["mobile_required"] is True
    assert combine_rules([other, "mobile"])["mobile_required"] is True
    assert combine_rules(["mobile", other])["mobile_required"] is True
    assert "mobile_required" not in combine_rules([other])


# project.yaml ---------------------------------------------------------------------------------------

def test_the_template_writes_a_combined_type(repo):
    write_template(repo, "Demo", project_type=["mobile", "llm"])
    data = yaml.safe_load((repo / ".moshpit" / "project.yaml").read_text())
    assert data["discovery"]["type"] == ["mobile", "llm"]
    assert Discovery(**data["discovery"]).type == ["mobile", "llm"]


def test_the_template_keeps_writing_one_type_as_a_plain_value(repo):
    write_template(repo, "Demo", project_type="llm")
    assert "discovery:\n  type: llm" in (repo / ".moshpit" / "project.yaml").read_text()


def test_the_template_refuses_an_unknown_type(repo):
    with pytest.raises(ValueError):
        write_template(repo, "Demo", project_type=["llm", "nope"])


def test_an_old_project_yaml_with_one_type_loads_as_a_list():
    assert Discovery(type="ai").type == ["ai"]
    assert Discovery().type == ["generic"]
    with pytest.raises(ValueError):
        Discovery(type=[])


# migration ------------------------------------------------------------------------------------------

def _v20_db(tmp_path: Path) -> Path:
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript((FIXTURES / "schema_v20_before_peak_window.sql").read_text())
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    conn.execute("INSERT INTO schema_version VALUES (20)")
    for i, ptype in enumerate(["ai", "", "generic", '["mobile", "llm"]', "retired-type"]):
        conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES (?, ?, 'P', '/r', 't')", (f"p{i}", f"u{i}"))
        conn.execute("INSERT INTO discovery (project_id, project_type, updated_at) VALUES (?, ?, 't')", (f"p{i}", ptype))
    conn.commit()
    conn.close()
    return path


def test_migration_turns_an_old_single_value_into_a_list_of_one(tmp_path):
    path = _v20_db(tmp_path)
    db.init_db(path)
    c = db.connect(path)
    got = {r["project_id"]: json.loads(r["project_type"]) for r in c.execute("SELECT project_id, project_type FROM discovery")}
    assert got == {"p0": ["ai"], "p1": ["generic"], "p2": ["generic"], "p3": ["mobile", "llm"], "p4": ["generic"]}


def test_migration_runs_again_without_harm(tmp_path):
    path = _v20_db(tmp_path)
    db.init_db(path)
    c = db.connect(path)
    db.migrate_project_types(c)
    c.commit()
    assert json.loads(c.execute("SELECT project_type FROM discovery WHERE project_id = 'p0'").fetchone()[0]) == ["ai"]


def test_a_null_value_gets_the_default_too(tmp_path):
    c = sqlite3.connect(tmp_path / "n.db")
    c.execute("CREATE TABLE discovery (project_id TEXT PRIMARY KEY, project_type TEXT)")
    c.executemany("INSERT INTO discovery VALUES (?, ?)", [("a", None), ("b", "mobile")])
    db.migrate_project_types(c)
    assert dict(c.execute("SELECT project_id, project_type FROM discovery")) == {"a": '["generic"]', "b": '["mobile"]'}


# API ------------------------------------------------------------------------------------------------

@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path / "api.db")) as c:
        yield c


def _create(client, repo, **extra):
    return client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo), **extra})


def test_the_api_accepts_a_string_and_answers_with_a_list(client, repo):
    r = _create(client, repo, project_type="ai")
    assert r.status_code == 201, r.text
    assert client.get("/v1/projects/demo/discovery").json()["project_type"] == ["ai"]


def test_the_api_accepts_a_list_and_answers_with_a_list(client, repo):
    r = _create(client, repo, project_type=["mobile", "llm"])
    assert r.status_code == 201, r.text
    assert client.get("/v1/projects/demo/discovery").json()["project_type"] == ["mobile", "llm"]
    assert yaml.safe_load((repo / ".moshpit" / "project.yaml").read_text())["discovery"]["type"] == ["mobile", "llm"]


def test_no_type_still_means_generic(client, repo):
    assert _create(client, repo).status_code == 201
    assert client.get("/v1/projects/demo/discovery").json()["project_type"] == ["generic"]


@pytest.mark.parametrize("bad", ["nope", "", [], ["ai", "nope"], [""], 5, "sk-ant-abc", ["ai", "sk-ant-abc"]])
def test_the_api_refuses_a_bad_type(client, tmp_path, bad):
    target = tmp_path.parent / f"{tmp_path.name}-bad"  # outside the data dir, which the path check denies
    r = client.post("/v1/projects", json={"name": "Bad", "repo_path": str(target), "create_repo": True, "project_type": bad})
    assert r.status_code == 422 and not target.exists()
    assert "sk-ant-abc" not in r.text  # the input is never echoed
    if not isinstance(bad, int):  # a number is refused by the request model before the handler's own message
        assert any(d.startswith("project_type: choose at least one type, each one of ") for d in r.json()["error"]["details"])


# agents at once and priority ------------------------------------------------------------------------

def test_one_default_for_max_agents_everywhere(client, repo):
    from moshpit.loader import DEFAULT_MAX_AGENTS, Limits
    assert DEFAULT_MAX_AGENTS == 6 and Limits().max_parallel_agents == DEFAULT_MAX_AGENTS
    assert client.get("/v1/queue").json()["default_max_agents"] == DEFAULT_MAX_AGENTS
    r = _create(client, repo)
    assert r.json()["max_parallel_agents"] == DEFAULT_MAX_AGENTS
    assert f"max_parallel_agents: {DEFAULT_MAX_AGENTS}" in (repo / ".moshpit" / "project.yaml").read_text()


def test_the_wizard_can_set_max_agents_and_share(client, repo):
    r = _create(client, repo, max_parallel_agents=3, share=2)
    assert r.status_code == 201, r.text
    assert r.json()["max_parallel_agents"] == 3 and r.json()["share"] == 2.0
    text = (repo / ".moshpit" / "project.yaml").read_text()
    assert "max_parallel_agents: 3" in text and "share: 2" in text


@pytest.mark.parametrize("bad", [0, -1, 1.5, "many"])
def test_the_api_refuses_a_bad_max_agents(client, tmp_path, bad):
    r = client.post("/v1/projects", json={"name": "Bad", "repo_path": str(tmp_path / "bad"), "create_repo": True,
                                          "max_parallel_agents": bad})
    assert r.status_code == 422 and not (tmp_path / "bad").exists()


def test_the_split_is_in_the_queue_route_and_the_overview(client, repo):
    assert client.get("/v1/queue").json()["split"] == []
    assert client.get("/v1/overview").json()["queue"]["split"] == []


def test_the_queue_shows_the_global_cap_when_set_and_none_when_unset(tmp_path, monkeypatch):
    monkeypatch.delenv("MOSHPIT_MAX_AGENTS", raising=False)
    with TestClient(create_app(tmp_path / "a.db")) as c:
        assert c.get("/v1/queue").json()["cap"] is None
    monkeypatch.setenv("MOSHPIT_MAX_AGENTS", "7")
    with TestClient(create_app(tmp_path / "b.db")) as c:
        assert c.get("/v1/queue").json()["cap"] == 7
