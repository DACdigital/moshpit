"""The forge section of integrations.yaml: validation, the mode and its once-per-state audit row."""

import datetime

import pytest
import yaml

from moshpit import audit
from moshpit.integrations import forge_config

TOKEN = "FAKE-forge-token"


@pytest.fixture
def env(tmp_path, conn, monkeypatch):
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    conn.commit()
    monkeypatch.setenv("MOSHPIT_FORGE_ACME", TOKEN)

    class E:
        pass
    e = E()
    e.conn, e.project, e.dir = conn, {"id": "p"}, tmp_path

    def write(forge="default", push="default"):
        doc = {"push": {"remote": "git@github.com:acme/repo.git", "key": "~/k"} if push == "default" else push}
        good = {"kind": "github", "host": "github.com", "token_env": "MOSHPIT_FORGE_ACME",
                "approved": {"by": "Owner", "at": datetime.date(2026, 12, 18)}}
        if forge is not None:
            doc["forge"] = good if forge == "default" else forge
        (tmp_path / "integrations.yaml").write_text(yaml.safe_dump({"p": doc}))
    e.write = write
    e.mode = lambda: forge_config.forge_mode(conn, e.project)
    e.rows = lambda: [x for x in audit.list_events(conn, "p")[0] if x["action"] == "forge config"]
    return e


def good(**over):
    base = {"kind": "github", "host": "github.com", "token_env": "MOSHPIT_FORGE_ACME",
            "approved": {"by": "Owner", "at": "2026-12-18"}}
    return {**base, **over}


def test_absent_section_is_off(env):
    env.write(forge=None)
    m = env.mode()
    assert (m.on, m.code) == (False, "absent")


def test_missing_file_is_off(env):
    m = env.mode()
    assert (m.on, m.code) == (False, "absent")


def test_present_without_approval_is_off_with_the_owner_message(env):
    f = good()
    del f["approved"]
    env.write(forge=f)
    m = env.mode()
    assert (m.on, m.code) == (False, "not_approved")
    assert "owner has not approved forge mode" in m.reason


def test_present_and_approved_is_on(env):
    env.write()
    m = env.mode()
    assert m.on and m.code == "on" and m.config.kind == "github" and m.config.host == "github.com"
    assert m.config.token_env == "MOSHPIT_FORGE_ACME"
    assert m.config.owner_repo == "acme/repo"


def test_the_token_is_read_at_use_and_not_kept_in_the_config(env):
    env.write()
    m = env.mode()
    assert m.config.token() == TOKEN
    assert TOKEN not in repr(m) and TOKEN not in str(m.reason)


@pytest.mark.parametrize("forge,needle", [
    (good(kind="bitbucket"), "kind"),
    (good(host="gitlab.com"), "host"),
    (good(token_env="GH_TOKEN"), "MOSHPIT_FORGE_"),
    (good(token_env="MOSHPIT_FORGE_UNSET"), "not set"),
    (good(approved={"by": "", "at": "2026-12-18"}), "approved.by"),
    (good(approved={"by": "Owner", "at": "yesterday"}), "approved.at"),
    (good(approved={"by": "Owner"}), "approved.at"),
    (good(approved="yes"), "approved"),
    ("on", "mapping"),
])
def test_invalid_sections_are_off_with_a_reason(env, forge, needle):
    env.write(forge=forge)
    m = env.mode()
    assert (m.on, m.code) == (False, "invalid")
    assert needle in m.reason


def test_an_empty_token_is_invalid(env, monkeypatch):
    monkeypatch.setenv("MOSHPIT_FORGE_ACME", "  ")
    env.write()
    assert env.mode().code == "invalid"
    assert forge_config.note_state(env.conn, env.project, env.mode()) is True
    d = env.rows()[0]["detail"]
    assert d["outcome"] == "refused" and "not set or is empty" in d["reason"] and TOKEN not in d["reason"]


def test_a_push_remote_is_needed_for_the_host_check(env):
    env.write(push=None)
    m = env.mode()
    assert m.code == "invalid" and "push.remote" in m.reason


def test_https_and_ssh_remotes_give_the_same_host(env):
    for remote in ("https://github.com/acme/repo.git", "ssh://git@github.com:22/acme/repo.git"):
        env.write(push={"remote": remote, "key": "k"})
        assert env.mode().on


def test_a_broken_file_is_off_and_never_raises(env):
    (env.dir / "integrations.yaml").write_text("p: [unclosed")
    m = env.mode()
    assert not m.on and m.code == "invalid"


def test_the_token_value_never_reaches_a_reason(env):
    env.write(forge=good(host="gitlab.com"))
    assert TOKEN not in env.mode().reason


def test_invalid_writes_one_audit_row_per_change_of_state(env):
    env.write(forge=good(kind="bitbucket"))
    for _ in range(3):
        forge_config.note_state(env.conn, env.project, env.mode())
    rows = env.rows()
    assert len(rows) == 1
    d = rows[0]["detail"]
    assert d["outcome"] == "refused" and "kind" in d["reason"] and d["step"] == "config"
    env.write(forge=good(host="gitlab.com"))  # another problem is another state
    forge_config.note_state(env.conn, env.project, env.mode())
    assert len(env.rows()) == 2
    env.write()  # fixed: one row, then quiet
    for _ in range(2):
        forge_config.note_state(env.conn, env.project, env.mode())
    rows = env.rows()
    assert len(rows) == 3 and rows[0]["detail"]["outcome"] == "ok"


def test_github_is_refused_on_any_host_but_github_com(env):
    env.write(push={"remote": "git@ghe.example.com:acme/repo.git", "key": "k"}, forge=good(host="ghe.example.com"))
    m = env.mode()
    assert (m.on, m.code) == (False, "invalid") and "github.com" in m.reason and "Enterprise" in m.reason


@pytest.mark.parametrize("name", ["MOSHPIT_FORGE_acme", "MOSHPIT_FORGE_A-B", "MOSHPIT_FORGE_A B", "MOSHPIT_FORGE_A\n"])
def test_the_token_env_name_must_match_the_full_pattern(env, monkeypatch, name):
    monkeypatch.setenv(name, "FAKE")
    env.write(forge=good(token_env=name))
    assert env.mode().code == "invalid"


def test_invalid_to_absent_says_the_section_was_removed(env):
    env.write(forge=good(kind="bitbucket"))
    forge_config.note_state(env.conn, env.project, env.mode())
    env.write(forge=None)
    assert forge_config.note_state(env.conn, env.project, env.mode()) is True
    assert env.rows()[0]["detail"]["reason"] == "forge section removed"
    assert forge_config.note_state(env.conn, env.project, env.mode()) is False


def test_valid_and_absent_write_nothing(env):
    env.write()
    forge_config.note_state(env.conn, env.project, env.mode())
    env.write(forge=None)
    forge_config.note_state(env.conn, env.project, env.mode())
    assert env.rows() == []
