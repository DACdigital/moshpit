"""A value in integrations.yaml that YAML reads but cannot build (an impossible date, a number with 5000 digits) is a
normal config error naming the key. A config message never repeats a value: it may be a secret."""

import pytest
from fastapi.testclient import TestClient

from moshpit import handoff
from moshpit.api import create_app
from moshpit.integrations import config, push

DIGITS = "7" * 5000
SECRET = "hunter2"


def write(data_dir, text):
    (data_dir / config.FILE).write_text(text)


@pytest.mark.parametrize(("text", "key"), [
    pytest.param("demo:\n  forge:\n    approved:\n      at: 2026-02-30\n", "demo.forge.approved.at", id="date"),
    pytest.param(f"demo:\n  lead_handoff:\n    min_age_s: {DIGITS}\n", "demo.lead_handoff.min_age_s", id="digits"),
    pytest.param(f"demo:\n  models:\n    - ok\n    - {DIGITS}\n", "demo.models.1", id="in-a-list"),
    pytest.param(f"demo:\n  push:\n    key: !!float {SECRET}\n", "demo.push.key", id="tagged-float"),
    pytest.param(f"demo:\n  push:\n    key: !!bool {SECRET}\n", "demo.push.key", id="tagged-bool"),
    pytest.param(f"demo:\n  push:\n    key: !!timestamp {SECRET}\n", "demo.push.key", id="tagged-date"),
    pytest.param("demo:\n  push:\n    2026-02-30: x\n", "demo.push", id="the-key-itself"),
    pytest.param(f"a: &a [*a]\nb: {DIGITS}\n", "b", id="a-loop-beside-it"),
])
@pytest.mark.parametrize("read", [config.load, lambda d: handoff.read_config(d, "demo")], ids=["load", "handoff"])
def test_a_value_that_cannot_be_built_names_the_key_and_not_the_value(tmp_path, read, text, key):
    write(tmp_path, text)

    with pytest.raises(config.ConfigError) as e:
        read(tmp_path)

    message = str(e.value)
    assert message.startswith(f"{config.FILE}: {key} is not a valid value (")
    assert SECRET not in message and "7777" not in message and "2026-02-30" not in message


@pytest.mark.parametrize(("section", "read", "key"), [
    pytest.param("review_posting: {enabled: hunter2}", lambda d: config.review_posting_enabled(d, "demo"),
                 "review_posting.enabled", id="review-posting"),
    pytest.param("lead_handoff: {enabled: hunter2}", lambda d: handoff.read_config(d, "demo"),
                 "lead_handoff.enabled", id="handoff-enabled"),
    pytest.param("lead_handoff: {merged_tasks: hunter2}", lambda d: handoff.read_config(d, "demo"),
                 "lead_handoff.merged_tasks", id="handoff-number"),
])
def test_a_wrong_value_is_not_repeated(tmp_path, section, read, key):
    write(tmp_path, f"demo:\n  {section}\n")

    with pytest.raises(config.ConfigError) as e:
        read(tmp_path)

    assert key in str(e.value) and SECRET not in str(e.value)


@pytest.fixture
def client(tmp_path):
    app = create_app(tmp_path / "db" / "m.db")
    with TestClient(app) as c:
        c.db_path = tmp_path / "db" / "m.db"
        yield c


def test_the_project_page_names_the_key_instead_of_failing(client, repo):
    assert client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}).status_code == 201
    write(client.db_path.parent, "demo:\n  forge:\n    approved:\n      at: 2026-02-30\n")

    r = client.get("/v1/projects/demo")

    assert r.status_code == 200, r.text
    assert "demo.forge.approved.at is not a valid value" in r.json()["config_error"]


def test_broken_yaml_does_not_quote_the_line_to_the_handoff(tmp_path):
    write(tmp_path, f"demo:\n  push: {{token: {SECRET}\n")

    with pytest.raises(config.ConfigError) as e:
        handoff.read_config(tmp_path, "demo")

    assert "cannot be read" in str(e.value) and SECRET not in str(e.value)


@pytest.mark.parametrize("read", [config.load, lambda d: handoff.read_config(d, "demo")], ids=["load", "handoff"])
@pytest.mark.parametrize("value", [f"!{SECRET}", f"!!{SECRET}", f"*{SECRET}"], ids=["tag", "long-tag", "alias"])
def test_the_parser_words_do_not_repeat_a_value(tmp_path, read, value):
    write(tmp_path, f"demo:\n  push:\n    key: {value}\n")

    with pytest.raises(config.ConfigError) as e:
        read(tmp_path)

    message = str(e.value)
    assert "integrations.yaml cannot be read" in message and "line 3, column 10" in message
    assert SECRET not in message


@pytest.mark.parametrize(("text", "key"), [
    ("base: &b {token: x}\ndemo: {<<: *b, forge: {approved: {at: 2026-02-30}}}\n", "demo.forge.approved.at"),
    ("demo: {<<: {forge: {at: 2026-02-30}}}\n", "demo.forge.at"),
], ids=["merged-alias", "inside-the-merged-mapping"])
def test_a_merge_does_not_change_the_key_that_is_named(tmp_path, text, key):
    write(tmp_path, text)

    with pytest.raises(config.ConfigError, match=key.replace(".", r"\.")):
        config.load(tmp_path)


@pytest.mark.parametrize("branch", ["main", "a b"], ids=["plain", "bad-branch"])
def test_a_wrong_branch_entry_is_named_by_its_position(branch):
    with pytest.raises(config.ConfigError) as e:
        push.branch_allowed(["main", f"{SECRET}[x"], branch)

    assert "push.branches entry 2" in str(e.value) and SECRET not in str(e.value)


def test_a_collection_used_as_a_key_is_not_taken_for_the_bad_value(tmp_path):
    write(tmp_path, "x: {? !unknown [k] : 1}\ny: 2026-02-30\n")

    with pytest.raises(config.ConfigError, match="integrations.yaml: y is not a valid value"):
        config.load(tmp_path)


def test_any_other_failure_of_the_handoff_read_names_only_its_type(tmp_path, monkeypatch):
    write(tmp_path, "demo: {}\n")

    def fail(path):
        raise MemoryError(SECRET)

    monkeypatch.setattr(handoff, "read_text_safe", fail)

    with pytest.raises(config.ConfigError) as e:
        handoff.read_config(tmp_path, "demo")

    assert str(e.value) == "integrations.yaml cannot be read: MemoryError"
