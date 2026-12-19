"""The forge token lives in a file: where it is read, when, and what makes the file refused."""

import json
import os
import subprocess

import pytest
import yaml

from moshpit.integrations import forge, forge_config
from tests.forge_helpers import write_token

TOKEN = "FAKE-file-token"


@pytest.fixture
def env(tmp_path, conn, data_dir):
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at, main_branch) VALUES ('p', 'u', 'P', '/r', 't', 'main')")
    conn.commit()
    write_token(data_dir, "acme", TOKEN)
    (data_dir / "integrations.yaml").write_text(yaml.safe_dump({"p": {
        "push": {"remote": "git@github.com:acme/repo.git", "key": "~/k"},
        "forge": {"kind": "github", "host": "github.com", "token": "acme",
                  "approved": {"by": "Owner", "at": "2026-12-18"}}}}))

    class E:
        pass
    e = E()
    e.conn, e.dir, e.project = conn, data_dir, {"id": "p", "main_branch": "main", "repo_path": "/r"}
    e.task = {"id": "T-1", "title": "t", "description": "d", "branch": "task/T-1"}
    e.mode = lambda: forge_config.forge_mode(conn, e.project)
    e.path = data_dir / "forge" / "acme.token"
    return e


def test_the_token_is_read_only_at_the_call_and_a_changed_file_is_used_at_once(env):
    seen = []

    def runner(argv, stdin=None, cwd=None, env=None):
        seen.append(env["GH_TOKEN"])
        return subprocess.CompletedProcess(argv, 0, "{}", "")
    cfg = env.mode().config
    forge.mark_ready(env.conn, env.project, env.task, cfg, 7, runner=runner)
    env.path.write_text("FAKE-second-token\n")  # same config object: nothing is cached
    forge.mark_ready(env.conn, env.project, env.task, cfg, 7, runner=runner)
    assert seen == [TOKEN, "FAKE-second-token"]


def test_the_config_never_holds_the_value(env):
    cfg = env.mode().config
    assert TOKEN not in repr(cfg) and TOKEN not in repr(vars(cfg)) and TOKEN not in str(env.mode())


def test_a_token_removed_after_validation_is_refused_at_the_call_and_gh_is_not_run(env):
    cfg = env.mode().config
    env.path.unlink()
    calls = []
    out = forge.mark_ready(env.conn, env.project, env.task, cfg, 7, runner=lambda *a, **k: calls.append(a))
    assert out["ok"] is False and out["kind"] == "refused" and calls == []
    assert str(env.dir) not in out["reason"]


def _symlink(e):
    target = e.dir / "elsewhere"
    target.write_text(TOKEN)
    target.chmod(0o600)
    e.path.unlink()
    e.path.symlink_to(target)


def _directory(e):
    e.path.unlink()
    e.path.mkdir()


def _fifo(e):
    e.path.unlink()
    os.mkfifo(e.path, 0o600)


def _group(e):
    e.path.chmod(0o640)


def _other(e):
    e.path.chmod(0o604)


def _world(e):
    e.path.chmod(0o666)


def _empty(e):
    e.path.write_text("")


def _blank(e):
    e.path.write_text(" \n")


def _missing(e):
    e.path.unlink()


CASES = {"symlink": (_symlink, "symlink"), "directory": (_directory, "regular file"), "fifo": (_fifo, "regular file"),
         "group-readable": (_group, "0600"), "other-readable": (_other, "0600"), "world-writable": (_world, "0600"),
         "empty": (_empty, "empty"), "missing": (_missing, "missing")}


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_refused_file_makes_the_section_invalid_with_a_short_reason(env, case):
    mutate, needle = CASES[case]
    mutate(env)
    m = env.mode()
    assert (m.on, m.code) == (False, "invalid")
    assert needle in m.reason
    assert str(env.dir) not in m.reason and TOKEN not in m.reason and "acme.token" not in m.reason


@pytest.mark.parametrize("case", ["symlink", "directory", "fifo", "group-readable", "other-readable", "empty", "blank"])
def test_a_refused_file_is_refused_at_the_call_too(env, case):
    cfg = env.mode().config
    mutate = _blank if case == "blank" else CASES[case][0]
    mutate(env)
    with pytest.raises(forge_config.TokenFileError) as e:
        cfg.token()
    assert str(env.dir) not in str(e.value) and TOKEN not in str(e.value)


def test_a_file_of_another_owner_is_refused(env, monkeypatch):
    real = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: real + 1)
    m = env.mode()
    assert m.code == "invalid" and "owned" in m.reason and str(env.dir) not in m.reason


def test_a_mode_0400_file_is_accepted(env):
    env.path.chmod(0o400)
    assert env.mode().config.token() == TOKEN


def test_the_file_is_opened_without_following_symlinks(env, monkeypatch):
    flags = []
    real = os.open

    def spy(path, fl, *a, **k):
        if str(path).endswith(".token"):  # the operator's integrations.yaml is read with follow_symlinks, by design
            flags.append(fl)
        return real(path, fl, *a, **k)
    monkeypatch.setattr(os, "open", spy)
    env.mode().config.token()
    assert flags and all(f & os.O_NOFOLLOW for f in flags)


def test_a_symlink_swapped_in_after_validation_is_refused_at_the_call(env):
    cfg = env.mode().config
    _symlink(env)
    with pytest.raises(forge_config.TokenFileError, match="symlink"):
        cfg.token()


def test_the_value_is_stripped(env):
    env.path.write_text(f"  {TOKEN}\n")
    assert env.mode().config.token() == TOKEN


def test_a_reason_in_the_audit_row_has_no_path_or_token(env):
    _group(env)
    forge_config.note_state(env.conn, env.project, env.mode())
    rows = [dict(r) for r in env.conn.execute("SELECT detail FROM audit_event WHERE action = 'forge config'")]
    text = json.dumps(rows)
    assert "0600" in text and str(env.dir) not in text and TOKEN not in text
