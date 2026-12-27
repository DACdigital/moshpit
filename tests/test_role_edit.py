"""A proposed role: what is checked before the gate and when only a person may approve it.

The project is a real git repository in a temporary folder."""

import contextlib
import json

import pytest

from moshpit import db, role_edit
from moshpit.gates.errors import GateError
from tests.conftest import run_git
from tests.test_prompt_edit import KEY, api  # noqa: F401

LEAD = "A-01"
FILE = ".moshpit/roles/scribe.md"
ROLE = {"id": "scribe", "purpose": "Writes notes.", "prompt": "Write short notes.", "mode": "plan",
        "tools": {"allow": ["Read"], "deny": ["Bash(git push*)", "Bash(rm -rf*)"]}}


@contextlib.contextmanager
def conn(api):  # noqa: F811
    with contextlib.closing(db.connect(api.app.state.db_path)) as c:
        yield c


def sql(api, statement, *args):  # noqa: F811
    with conn(api) as c:
        c.execute(statement, args)
        c.commit()


def propose(api, agent=LEAD, **fields):  # noqa: F811
    with conn(api) as c:
        return role_edit.proposal(c, "demo", agent, {**ROLE, **fields}, api.app.state.runs.data_dir)


def state(api):  # noqa: F811
    with conn(api) as c:
        rows = c.execute("SELECT id, status, tools, prompt FROM role WHERE project_id = 'demo' ORDER BY id")
        return ([tuple(r) for r in rows], run_git(api.repo, "rev-parse", "HEAD"),
                run_git(api.repo, "status", "--porcelain"))


def code(call):
    with pytest.raises(GateError) as e:
        call()
    return e.value.code


def test_a_proposal_writes_nothing_and_shows_the_whole_file(api):  # noqa: F811
    before = state(api)
    p = propose(api)
    assert p["why_person"] == [] and p["base"] is None and state(api) == before
    assert "+Write short notes." in p["diff"] and "+  usd_per_task: 10.0" in p["diff"]


PROPOSER = "of the proposer"
MORE = {
    "tool": ({"tools": {"allow": ["Read", "Write"], "deny": ROLE["tools"]["deny"]}},
             ["allows tools the proposer does not have: Write"]),
    "deny": ({"tools": {"allow": ["Read"], "deny": []}},
             ["drops deny rules of the proposer: Bash(git push*), Bash(rm -rf*)"]),
    "server": ({"mcp_servers": ["mail"]}, ["adds MCP servers the proposer does not have: mail"]),
    "mode": ({"mode": "build"}, ["builds, the proposer only plans"]),
    "usd": ({"budget": {"usd_per_task": 11, "max_turns": 60}}, [f"raises usd_per_task {PROPOSER} from 10 to 11"]),
    "unlimited": ({"budget": {}}, [f"raises usd_per_task {PROPOSER} from 10 to no limit",
                                   f"raises max_turns {PROPOSER} from 60 to no limit"]),
    "sessions": ({"context": {"max_sessions_per_task": 4}}, [f"raises max_sessions_per_task {PROPOSER} from 3 to 4"]),
    "rules": ({"rule_sets": ["process"]}, ["drops rule sets of the proposer: security"]),
}


@pytest.mark.parametrize("name", MORE)
def test_more_than_the_proposer_has_needs_a_person(api, name):  # noqa: F811
    fields, why = MORE[name]
    assert propose(api, **fields)["why_person"] == why


@pytest.mark.parametrize("oid", ["fetcher", "reviewer"])
def test_a_role_id_moshpit_ships_needs_a_person(api, oid):  # noqa: F811
    with conn(api) as c:
        p = role_edit.proposal(c, "demo", LEAD, {"id": oid, "purpose": "Other."}, api.app.state.runs.data_dir)
    assert f"moshpit gives the role id {oid} rights of its own" in p["why_person"]


def test_the_lead_role_id_and_a_proposer_with_no_role_need_a_person(api):  # noqa: F811
    sql(api, "UPDATE project SET lead_role = 'scribe'")
    assert propose(api)["why_person"] == ["moshpit gives the role id scribe rights of its own"]
    with conn(api) as c:
        role = role_edit.RoleDef(**{**ROLE, "name": "n", "label": "N", "model": "sonnet",
                                    "avatar_family": {"base": "a", "color": "b", "glyph": "c"}})
        assert role_edit.needs_person(c, "demo", "A-99", role) == ["the proposing agent has no role to compare with"]
    assert code(lambda: propose(api, agent="A-99")) == "AGENT_NOT_FOUND"


BAD = {
    "id": {"id": "../x"},
    "rules": {"rule_sets": ["nope"]},
    "command": {"eval_command": "make eval"},
    "gates": {"gates": {"merge": {"mode": "auto"}}},
    "hidden": {"purpose": "safe\u202etext"},
    "control": {"purpose": "a\x07"},
    "control-in-a-list": {"tools": {"allow": ["Read"], "deny": [*ROLE["tools"]["deny"], "Read(a\x07)"]}},
    "secret": {"prompt": f"use {KEY}"},
    "empty": {"prompt": " "},
    "marker": {"purpose": "a --- b"},
    "unknown": {"sudo": True},
    "turns-0": {"budget": {"usd_per_task": 1, "max_turns": 0}},
    "usd-0": {"budget": {"usd_per_task": 0, "max_turns": 1}},
    "usd-below-0": {"budget": {"usd_per_task": -5, "max_turns": 1}},
    "usd-nan": {"budget": {"usd_per_task": float("nan"), "max_turns": 1}},
    "usd-inf": {"budget": {"usd_per_task": float("inf"), "max_turns": 1}},
    "sessions-below-0": {"context": {"max_sessions_per_task": -1}},
    "handoff-99": {"context": {"handoff_at": 99}},
    "handoff-0": {"context": {"handoff_at": 0}},
    "warn-2": {"context": {"warn_at": 2}},
    "no-model": {"model": " "},
    "no-endpoint": {"model": "local:nowhere/x"},
    "half-local": {"model": "local:nowhere"},
    "local-worker": {"worker": "local"},
}


@pytest.mark.parametrize("name", BAD)
def test_a_bad_role_is_refused(api, name):  # noqa: F811
    assert code(lambda: propose(api, **BAD[name])) == "BAD_ROLE"


def test_a_change_of_a_role_keeps_what_it_does_not_name(api):  # noqa: F811
    with conn(api) as c:
        p = role_edit.proposal(c, "demo", LEAD, {"id": "backend-dev", "purpose": "Builds the backend."}, api.app.state.runs.data_dir)
        now = role_edit.proposal(c, "demo", LEAD, {"id": "backend-dev", "model": "opus"}, api.app.state.runs.data_dir)
    assert p["base"] and "+purpose: Builds the backend." in p["diff"] and "Bash(uv run*)" not in "".join(
        line for line in p["diff"].splitlines() if line.startswith(("+", "-")))
    assert "+model: opus" in now["diff"]


def test_a_role_file_that_cannot_be_trusted_is_refused(api, tmp_path):  # noqa: F811
    f = api.repo / FILE
    f.write_text("---\n")
    assert code(lambda: propose(api)) == "ROLE_UNCOMMITTED"
    f.unlink()
    f.symlink_to(tmp_path / "elsewhere")
    assert code(lambda: propose(api)) == "ROLE_UNREADABLE"
    f.unlink()
    run_git(api.repo, "checkout", "-q", "-b", "side")
    assert code(lambda: propose(api)) == "NOT_ON_MAIN"


def test_a_role_that_would_not_change_or_lost_its_file_is_refused(api):  # noqa: F811
    with conn(api) as c:
        assert code(lambda: role_edit.proposal(c, "demo", LEAD, {"id": "backend-dev"}, api.app.state.runs.data_dir)) == "ROLE_SAME"
    (api.repo / ".moshpit" / "roles" / "backend-dev.md").unlink()
    assert code(lambda: propose(api, id="backend-dev")) == "ROLE_UNREADABLE"


NARROW = {"tools": {"allow": ["Read"], "deny": [*ROLE["tools"]["deny"], "Read(private/**)"]},
          "budget": {"usd_per_task": 1, "max_turns": 5}, "context": {"max_sessions_per_task": 1}}
# within the lead's own rights, but more than the narrow role has
WIDER = {
    "tool": ({"tools": {**NARROW["tools"], "allow": ["Read", "Grep"]}}, "allows tools the role now"),
    "deny": ({"tools": {**NARROW["tools"], "deny": ROLE["tools"]["deny"]}}, "drops deny rules of the role now"),
    "usd": ({"budget": {"usd_per_task": 10, "max_turns": 5}}, "raises usd_per_task of the role now from 1 to 10"),
    "turns": ({"budget": {"usd_per_task": 1, "max_turns": 6}}, "raises max_turns of the role now"),
    "sessions": ({"context": {"max_sessions_per_task": 2}}, "raises max_sessions_per_task of the role now"),
    "rules": ({"rule_sets": []}, "drops rule sets of the role now"),
}


def in_repo(api, text):  # noqa: F811
    (api.repo / FILE).write_text(text)
    run_git(api.repo, "add", FILE)
    run_git(api.repo, "commit", "-q", "-m", "by hand")


@pytest.mark.parametrize("name", WIDER)
def test_more_than_the_role_has_now_needs_a_person(api, name):  # noqa: F811
    in_repo(api, propose(api, **NARROW)["text"])
    assert api.post("/v1/projects/demo/sync").status_code == 200
    fields, why = WIDER[name]
    found = propose(api, **{**NARROW, **fields})["why_person"]
    assert any(w.startswith(why) for w in found), found
    assert name == "rules" or not any("the proposer" in w for w in found), found  # within the lead's own rights


def test_bringing_back_a_retired_role_needs_a_person(api):  # noqa: F811
    in_repo(api, propose(api)["text"].replace("status: active", "status: retired"))
    assert api.post("/v1/projects/demo/sync").status_code == 200
    assert propose(api)["why_person"] == ["makes a retired role active"]


def test_the_agent_sets_neither_the_status_nor_the_author(api):  # noqa: F811
    text = propose(api, status="retired", created_by="moshpit")["text"]
    assert "\nstatus: active\n" in text and "\ncreated_by: agent:A-01\n" in text


def test_a_role_file_that_is_not_loaded_yet_is_refused(api):  # noqa: F811
    text = propose(api)["text"]
    in_repo(api, text)
    assert code(lambda: propose(api, purpose="Other.")) == "ROLE_NOT_SYNCED"
    assert api.post("/v1/projects/demo/sync").status_code == 200
    in_repo(api, text.replace("model: sonnet", "model: opus"))
    assert code(lambda: propose(api, purpose="Other.")) == "ROLE_NOT_SYNCED"


@pytest.mark.parametrize("text", ["no front matter\n", "x---\nid: scribe\n---\ny\n", "---\nid: scribe\n---\ny\n", "---\nid: scribe\n",
                                  "---\n: [\n---\ny\n", "---\n- a\n---\ny\n", "---\n",
                                  "---\nid: !!bool maybe\n---\ny\n"],
                         ids=["none", "not-at-start", "fields", "no-end", "yaml", "list", "open", "tag-value"])
def test_a_damaged_role_file_is_refused(api, text):  # noqa: F811
    in_repo(api, text)
    assert code(lambda: propose(api)) == "ROLE_UNREADABLE"


def test_a_whole_role_below_other_text_is_refused(api):  # noqa: F811
    text = propose(api)["text"]
    in_repo(api, text)
    assert api.post("/v1/projects/demo/sync").status_code == 200
    in_repo(api, f"x\n{text}")
    assert code(lambda: propose(api, purpose="Other.")) == "ROLE_UNREADABLE"


SETUP = {"tools": {"allow": ["Read"], "deny": [*ROLE["tools"]["deny"], "Read(secret/**)"]},
         "budget": {"usd_per_task": 1, "max_turns": 3}, "context": {"max_sessions_per_task": 1},
         "rule_sets": ["process", "security", "mobile"]}


def test_the_settings_of_the_agent_count_and_a_new_role_starts_from_them(api):  # noqa: F811
    sql(api, "UPDATE agent SET setup = ? WHERE id = ?", json.dumps(SETUP), LEAD)
    assert propose(api, budget={"usd_per_task": 10, "max_turns": 3}, tools=SETUP["tools"], context=SETUP["context"],
                   rule_sets=SETUP["rule_sets"])["why_person"] == [f"raises usd_per_task {PROPOSER} from 1 to 10"]
    with conn(api) as c:
        new = role_edit.proposal(c, "demo", LEAD, {"id": "scribe", "purpose": "p", "prompt": "Write.", "mode": "plan"},
                                 api.app.state.runs.data_dir)
    assert new["why_person"] == []
    for line in ("usd_per_task: 1.0", "max_turns: 3", "max_sessions_per_task: 1", "- Read(secret/**)", "- mobile"):
        assert line in new["text"], line


def endpoints(api):  # noqa: F811
    d = api.app.state.runs.data_dir
    d.mkdir(parents=True, exist_ok=True)
    (d / "integrations.yaml").write_text(
        "demo: {models: {endpoints: {box: {url: 'http://127.0.0.1:1'}, rack: {url: 'http://127.0.0.1:2'}}}}\n")


MODELS = {
    "cheaper": ("sonnet", "haiku", ""),
    "to-endpoint": ("sonnet", "local:box/x", ": project text then goes to the endpoint box"),
    "to-claude": ("local:box/x", "sonnet", ": project text then goes to the Claude provider"),
    "other-endpoint": ("local:box/x", "local:rack/x", ": project text then goes to the endpoint rack"),
    "same-endpoint": ("local:box/x", "local:box/y", ""),
}


@pytest.mark.parametrize("name", MODELS)
def test_a_new_model_of_a_role_needs_a_person_who_reads_where_the_text_goes(api, name):  # noqa: F811
    old, new, goes = MODELS[name]
    endpoints(api)
    assert propose(api, model=new)["why_person"] == []  # a new role has no value to change
    in_repo(api, propose(api, model=old)["text"])
    assert api.post("/v1/projects/demo/sync").status_code == 200
    assert propose(api, model=new)["why_person"] == [f"changes the model from {old} to {new}{goes}"]


def test_a_new_worker_type_of_a_role_needs_a_person(api):  # noqa: F811
    in_repo(api, propose(api)["text"].replace("worker: claude", "worker: local"))
    assert api.post("/v1/projects/demo/sync").status_code == 200
    assert propose(api, worker="claude")["why_person"] == ["changes the worker type from local to claude"]


def test_a_deleted_role_file_that_is_still_loaded_is_refused(api):  # noqa: F811
    run_git(api.repo, "rm", "-q", ".moshpit/roles/backend-dev.md")
    run_git(api.repo, "commit", "-q", "-m", "by hand")
    assert code(lambda: propose(api, id="backend-dev")) == "ROLE_NOT_SYNCED"


def test_a_role_with_an_eval_command_can_be_changed(api):  # noqa: F811
    in_repo(api, propose(api)["text"].replace("\nbudget:", "\neval_command: make eval\nbudget:"))
    assert api.post("/v1/projects/demo/sync").status_code == 200
    assert "eval_command: make eval" in propose(api, purpose="Other.")["text"]


def test_the_refusal_until_synced_names_the_command(api):  # noqa: F811
    in_repo(api, propose(api)["text"])
    with pytest.raises(GateError, match="`moshpit init <project folder>`"):
        propose(api)


def test_a_local_model_with_unreadable_settings_is_refused(api):  # noqa: F811
    (api.app.state.runs.data_dir).mkdir(parents=True, exist_ok=True)
    (api.app.state.runs.data_dir / "integrations.yaml").write_text("a: [\n")
    with pytest.raises(GateError, match="cannot be read"):
        propose(api, model="local:box/x")
