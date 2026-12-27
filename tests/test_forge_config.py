"""The forge section of integrations.yaml: validation, the mode and its once-per-state audit row."""

import datetime

import pytest
import yaml

from moshpit import audit
from moshpit.integrations import forge_config
from tests.forge_helpers import write_token

TOKEN = "FAKE-forge-token"


@pytest.fixture
def env(tmp_path, conn, monkeypatch, data_dir):
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    conn.commit()
    write_token(data_dir, "acme", TOKEN)

    class E:
        pass
    e = E()
    e.conn, e.project, e.dir = conn, {"id": "p"}, data_dir

    def write(forge="default", push="default"):
        doc = {"push": {"remote": "git@github.com:acme/repo.git", "key": "~/k"} if push == "default" else push}
        good = {"kind": "github", "host": "github.com", "token": "acme",
                "approved": {"by": "Owner", "at": datetime.date(2026, 12, 18)}}
        if forge is not None:
            doc["forge"] = good if forge == "default" else forge
        (data_dir / "integrations.yaml").write_text(yaml.safe_dump({"p": doc}))
    e.write = write
    e.mode = lambda: forge_config.forge_mode(conn, e.project)
    e.rows = lambda: [x for x in audit.list_events(conn, "p")[0] if x["action"] == "forge config"]
    return e


def good(**over):
    base = {"kind": "github", "host": "github.com", "token": "acme",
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
    # the note is plain and short: what happened, then what to do next
    assert m.reason == ("Forge mode is off: the forge section needs approved: {by, at} in integrations.yaml. "
                        "Tasks are merged locally.")
    assert len(m.reason.split()) <= 30


def test_present_and_approved_is_on(env):
    env.write()
    m = env.mode()
    assert m.on and m.code == "on" and m.config.kind == "github" and m.config.host == "github.com"
    assert m.config.token_name == "acme"
    assert m.config.owner_repo == "acme/repo"


def test_the_token_is_read_at_use_and_not_kept_in_the_config(env):
    env.write()
    m = env.mode()
    assert m.config.token() == TOKEN
    assert TOKEN not in repr(m) and TOKEN not in str(m.reason)


def test_no_checks_is_off_unless_a_person_signed_it(env):
    env.write()
    assert env.mode().config.no_checks is False
    env.write(forge=good(no_checks={"by": "Owner", "at": "2026-12-27"}))
    m = env.mode()
    assert (m.on, m.config.no_checks) == (True, True)


@pytest.mark.parametrize("forge,needle", [
    (good(kind="bitbucket"), "kind"),
    (good(host="gitlab.com"), "host"),
    (good(token="GH_TOKEN"), "token name"),
    (good(token="nofile"), "missing"),
    (good(token_env="MOSHPIT_FORGE_ACME", token=None), "forge.token is missing"),
    (good(approved={"by": "", "at": "2026-12-18"}), "approved.by"),
    (good(approved={"by": "Owner", "at": "yesterday"}), "approved.at"),
    (good(approved={"by": "Owner"}), "approved.at"),
    (good(approved="yes"), "approved"),
    (good(no_checks=True), "no_checks must be a mapping"),
    (good(no_checks={"by": " ", "at": "2026-12-27"}), "no_checks.by"),
    (good(no_checks={"by": "Owner"}), "no_checks.at"),
    ("on", "mapping"),
])
def test_invalid_sections_are_off_with_a_reason(env, forge, needle):
    env.write(forge=forge)
    m = env.mode()
    assert (m.on, m.code) == (False, "invalid")
    assert needle in m.reason


def test_an_empty_token_is_invalid(env):
    write_token(env.dir, "acme", "")
    env.write()
    assert env.mode().code == "invalid"
    assert forge_config.note_state(env.conn, env.project, env.mode()) is True
    d = env.rows()[0]["detail"]
    assert d["outcome"] == "refused" and "empty" in d["reason"] and TOKEN not in d["reason"]
    assert str(env.dir) not in d["reason"]


def test_a_push_remote_is_needed_for_the_host_check(env):
    env.write(push=None)
    m = env.mode()
    assert m.code == "invalid" and "push.remote" in m.reason


def test_https_and_ssh_remotes_give_the_same_host(env):
    for remote in ("https://github.com/acme/repo.git", "ssh://git@github.com:22/acme/repo.git"):
        env.write(push={"remote": remote, "key": "~/k"})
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
    env.write(push={"remote": "git@ghe.example.com:acme/repo.git", "key": "~/k"}, forge=good(host="ghe.example.com"))
    m = env.mode()
    assert (m.on, m.code) == (False, "invalid") and "github.com" in m.reason and "Enterprise" in m.reason


@pytest.mark.parametrize("name", ["Acme", "a b", "a/b", "../x", "a\n", "a.b", "", "a" * 65, "MOSHPIT_FORGE_ACME"])
def test_the_token_name_must_match_the_full_pattern(env, name):
    env.write(forge=good(token=name))
    m = env.mode()
    assert m.code == "invalid" and "token name" in m.reason


def test_a_name_of_64_characters_is_valid(env):
    write_token(env.dir, "a" * 64, TOKEN)
    env.write(forge=good(token="a" * 64))
    assert env.mode().on


@pytest.mark.parametrize("owner_repo", ["evil.example/o/r", "o/r/x", "o", "o/", "/r", "o/r s"])
def test_the_repository_path_must_be_owner_slash_repo(env, owner_repo):
    env.write(push={"remote": f"git@github.com:{owner_repo}.git", "key": "~/k"})
    m = env.mode()
    assert m.code == "invalid" and "owner/repo" in m.reason


def test_a_remote_naming_another_host_in_its_path_is_refused(env):
    env.write(push={"remote": "git@github.com:evil.example/o/r.git", "key": "~/k"})
    assert env.mode().code == "invalid"


@pytest.mark.parametrize("repo", ["acme/repo", "A-b_c.d/e.f-g_h"])
def test_a_plain_owner_and_repo_is_valid(env, repo):
    env.write(push={"remote": f"git@github.com:{repo}.git", "key": "~/k"})
    m = env.mode()
    assert m.on and m.config.owner_repo == repo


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


# A GitHub token in the start environment ---------------------------------------------------------------------

@pytest.fixture
def start_env(monkeypatch):
    """The names moshpit was started with; the test sets them without touching the real process."""
    from moshpit import startup
    names = set()
    monkeypatch.setattr(startup, "start_env_names", lambda: set(names))
    return names


@pytest.mark.parametrize("name", ["GH_TOKEN", "GITHUB_TOKEN"])
def test_forge_mode_is_not_on_when_the_start_environment_has_a_github_token(env, start_env, name):
    env.write()
    assert env.mode().on
    start_env.add(name)
    m = env.mode()
    assert (m.on, m.code) == (False, "invalid")
    assert m.reason == f"{name} is set in moshpit's environment; unset it and restart"


def test_fixing_the_section_at_runtime_does_not_turn_forge_mode_on_under_a_github_token(env, start_env):
    start_env.add("GH_TOKEN")
    env.write(forge=good(host="example.com"))  # invalid
    assert env.mode().on is False
    env.write()  # fixed while moshpit runs
    m = env.mode()
    assert m.on is False and "GH_TOKEN" in m.reason and "FAKE" not in m.reason


def test_a_github_token_does_not_hide_an_absent_section(env, start_env):
    start_env.add("GH_TOKEN")
    env.write(forge=None)
    assert env.mode().code == "absent"


def test_a_github_token_set_at_runtime_in_os_environ_is_not_read_by_forge_mode(env, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "FAKE-runtime-gh")
    monkeypatch.setenv("GITHUB_TOKEN", "FAKE-runtime-github")
    env.write()
    m = env.mode()
    assert m.on and m.config.token() == TOKEN
