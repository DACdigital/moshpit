"""AI attribution in the commits of the workers: off unless the project switches it on."""

import asyncio
import json

import pytest
import yaml

from moshpit.flow import hygiene
from moshpit.loader import LoadError, load_definition
from moshpit.template import write_template
from moshpit.workers.claude import ClaudeAdapter
from tests.fakes import FakeSDK
from tests.test_claude_adapter import collect, spec
from tests.test_engine_gate import api, start  # noqa: F401  (api is a fixture)
from tests.waiting import until

NONE = {"commit": "", "pr": "", "sessionUrl": False}


@pytest.fixture(autouse=True)
def user_config(tmp_path, monkeypatch):
    """The user's own config file, outside any repo. It lets projects live under the test folder, as the default one
    of the tests does."""
    path = tmp_path / "user-config.yaml"
    path.write_text(f"fs:\n  roots: ['{tmp_path.parent}']\n")
    monkeypatch.setenv("MOSHPIT_CONFIG", str(path))
    return path


def user_rule(user_config):
    user_config.write_text(user_config.read_text() + "hygiene:\n  no_ai_attribution: true\n")


def set_hygiene(project_yaml, **values):
    doc = yaml.safe_load(project_yaml.read_text())
    doc["hygiene"] = values
    project_yaml.write_text(yaml.safe_dump(doc, sort_keys=False))


def settings_for(tmp_path, **kw) -> dict:
    sdk = FakeSDK()
    adapter = ClaudeAdapter(sdk)

    async def go():
        handle = await adapter.start(spec(tmp_path, **kw))
        await collect(adapter, handle)
        await adapter.stop(handle)

    asyncio.run(go())
    return json.loads(sdk.clients[0].options.settings)


def test_the_worker_is_told_to_add_no_attribution(tmp_path):
    assert settings_for(tmp_path)["attribution"] == NONE


def test_switched_on_the_worker_keeps_its_own_default(tmp_path):
    assert "attribution" not in settings_for(tmp_path, ai_attribution=True)


@pytest.mark.parametrize("hygiene, told", [
    (None, NONE),
    ({"ai_attribution": False}, NONE),
    ({"ai_attribution": True}, None),
    ({"ai_attribution": True, "no_ai_attribution": True}, NONE),  # the loader refuses this; meanwhile nothing is added
])
def test_a_run_follows_the_project_file(api, repo, hygiene, told):  # noqa: F811
    if hygiene:
        set_hygiene(repo / ".moshpit" / "project.yaml", **hygiene)
    start(api)
    until(lambda: api.sdk.clients, "the run's client")
    assert json.loads(api.sdk.clients[0].options.settings).get("attribution") == told


@pytest.fixture
def project_file(repo):
    write_template(repo, "demo", commit=False)
    return repo / ".moshpit" / "project.yaml"


def both(problems) -> str:
    (line,) = [p for p in problems if "ai_attribution" in p]
    assert "hygiene.ai_attribution" in line and "hygiene.no_ai_attribution" in line, line
    return line


def test_both_settings_true_in_the_project_is_a_problem(repo, project_file):
    set_hygiene(project_file, ai_attribution=True, no_ai_attribution=True)
    with pytest.raises(LoadError) as e:
        load_definition(repo)
    assert "project.yaml" in both(e.value.problems)


def test_the_users_rule_against_the_projects_switch_is_a_problem(repo, project_file, user_config):
    user_rule(user_config)
    set_hygiene(project_file, ai_attribution=True)
    with pytest.raises(LoadError) as e:
        load_definition(repo)
    assert "user config" in both(e.value.problems)


@pytest.mark.parametrize("hygiene", [
    {"ai_attribution": True},
    {"ai_attribution": False, "no_ai_attribution": True},
    {"ai_attribution": True, "no_ai_attribution": False},  # the project's no wins over the user's rule
])
def test_settings_that_do_not_contradict_load(repo, project_file, user_config, hygiene):
    if "no_ai_attribution" in hygiene:
        user_rule(user_config)
    set_hygiene(project_file, **hygiene)
    assert load_definition(repo).project.hygiene.ai_attribution is hygiene["ai_attribution"]


def test_a_project_file_of_nested_brackets_does_not_stop_a_start(tmp_path):
    (tmp_path / ".moshpit").mkdir()
    (tmp_path / ".moshpit" / "project.yaml").write_text("[" * 100_000)
    assert hygiene.ai_attribution_on({"repo_path": str(tmp_path)}) is False


@pytest.mark.parametrize("value", ["true", 1])
def test_only_a_real_true_or_false_is_taken(repo, project_file, value):
    set_hygiene(project_file, ai_attribution=value)
    with pytest.raises(LoadError) as e:
        load_definition(repo)
    assert any("hygiene.ai_attribution" in p and "boolean" in p for p in e.value.problems), e.value.problems
