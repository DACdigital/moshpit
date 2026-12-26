"""Forge hardening: the neutralising of agent text, the token directory and file, the file rule of the deny list,
the owner/repo shape and the deploy key path."""

import json
import os
import re

import pytest

from moshpit.integrations import forge, forge_config
from moshpit.integrations.forge_config import TokenFileError, read_token_file
from moshpit.workers.claude import sandbox_settings
from tests.forge_helpers import write_token

ZWJ = "\u200d"


# Neutralising -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text", ["hi @@user", "x `@user", "é@user", "ping @user", "(@user)", "_@user_"])
def test_a_mention_is_neutralised(text):
    out = forge.neutralise(text)
    assert ZWJ in out and out.replace(ZWJ, "") == text
    assert not re.search(r"@(?=[A-Za-z0-9_])", out)


@pytest.mark.parametrize("text", ["a@b.c", "mail me at x@y.org", "v1@2"])
def test_an_email_address_is_kept(text):
    assert forge.neutralise(text) == text


@pytest.mark.parametrize("text", ["éfixes #1", "**Fixes** #1", "Fixes [#1](url)", "Fixes <https://github.com/o/r/issues/1>",
                                  "Fixes GH-1", "fixes gh-12", "_Closes_: #3", "`resolves` #4", "Fixed (#5)",
                                  "Fixes\u00a0#6"])
def test_a_closing_keyword_in_any_form_is_neutralised(text):
    out = forge.neutralise(text)
    assert ZWJ in out and out.replace(ZWJ, "") == text


@pytest.mark.parametrize("text", ["Fixes #12", "fixes #12", "CLOSES #3", "resolves: #5", "Closes acme/repo#8",
                                  "Fixed https://github.com/other/repo/issues/9", "resolve  #1"])
def test_the_plain_closing_forms_stay_neutralised(text):
    out = forge.neutralise(text)
    assert ZWJ in out and out.replace(ZWJ, "") == text


@pytest.mark.parametrize("text", ["See #12 for context.", "This prefixes the name", "Fixes the login bug",
                                  "the fix is in #", "closed the door"])
def test_text_without_a_reference_is_kept(text):
    assert forge.neutralise(text) == text


# The token directory ------------------------------------------------------------------------------------------

def test_a_symlinked_forge_dir_is_refused(tmp_path):
    real = tmp_path / "elsewhere"
    real.mkdir(mode=0o700)
    (real / "acme.token").write_text("FAKE-token")
    (real / "acme.token").chmod(0o600)
    data = tmp_path / "data"
    data.mkdir()
    (data / "forge").symlink_to(real)
    with pytest.raises(TokenFileError, match="symlink|directory"):
        read_token_file(data, "acme")


@pytest.mark.parametrize("mode", [0o777, 0o770, 0o755, 0o701])
def test_a_forge_dir_with_group_or_other_bits_is_refused(tmp_path, mode):
    p = write_token(tmp_path, "acme")
    p.parent.chmod(mode)
    with pytest.raises(TokenFileError, match="0700|permission"):
        read_token_file(tmp_path, "acme")
    p.parent.chmod(0o700)


def test_a_forge_dir_that_is_not_a_directory_is_refused(tmp_path):
    (tmp_path / "forge").write_text("x")
    with pytest.raises(TokenFileError):
        read_token_file(tmp_path, "acme")


def test_a_private_forge_dir_is_accepted(tmp_path):
    write_token(tmp_path, "acme", "FAKE-token")
    assert read_token_file(tmp_path, "acme") == "FAKE-token"


# The token file -----------------------------------------------------------------------------------------------

def put(tmp_path, data: bytes, name="acme"):
    d = tmp_path / "forge"
    d.mkdir(mode=0o700, exist_ok=True)
    d.chmod(0o700)
    p = d / f"{name}.token"
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return p


def test_a_file_over_64_kib_is_refused_not_cut(tmp_path):
    put(tmp_path, b"a" * (64 * 1024 + 1))
    with pytest.raises(TokenFileError, match="large|size|64"):
        read_token_file(tmp_path, "acme")


def test_a_file_of_exactly_64_kib_is_read(tmp_path):
    put(tmp_path, b"a" * (64 * 1024))
    assert len(read_token_file(tmp_path, "acme")) == 64 * 1024


def test_a_file_that_is_not_utf8_is_refused(tmp_path):
    put(tmp_path, b"FAKE-\xff\xfe-token")
    with pytest.raises(TokenFileError, match="UTF-8|text"):
        read_token_file(tmp_path, "acme")


def test_an_inner_newline_is_refused(tmp_path):
    put(tmp_path, b"FAKE-one\nFAKE-two\n")
    with pytest.raises(TokenFileError, match="line"):
        read_token_file(tmp_path, "acme")


@pytest.mark.parametrize("data", [b"FAKE-token\n", b"FAKE-token", b"FAKE-token\r\n"])
def test_one_trailing_newline_is_fine(tmp_path, data):
    put(tmp_path, data)
    assert read_token_file(tmp_path, "acme") == "FAKE-token"


def _fstat_with_uid(monkeypatch, kind, uid):
    """Make os.fstat report another owner for a directory (kind "dir") or a regular file (kind "file") only."""
    import stat as stat_mod
    from types import SimpleNamespace

    real = os.fstat
    test = stat_mod.S_ISDIR if kind == "dir" else stat_mod.S_ISREG

    def fake(fd):
        st = real(fd)
        if not test(st.st_mode):
            return st
        fields = {n: getattr(st, n) for n in dir(st) if n.startswith("st_")}
        fields["st_uid"] = uid
        return SimpleNamespace(**fields)

    monkeypatch.setattr(forge_config.os, "fstat", fake)


def test_a_token_file_of_another_owner_is_refused(tmp_path, monkeypatch):
    write_token(tmp_path, "acme", "FAKE-token")
    _fstat_with_uid(monkeypatch, "file", os.getuid() + 1)
    with pytest.raises(TokenFileError) as e:
        read_token_file(tmp_path, "acme")
    assert "the token file is not owned" in str(e.value)


def test_a_token_directory_of_another_owner_is_refused(tmp_path, monkeypatch):
    write_token(tmp_path, "acme", "FAKE-token")
    _fstat_with_uid(monkeypatch, "dir", os.getuid() + 1)
    with pytest.raises(TokenFileError) as e:
        read_token_file(tmp_path, "acme")
    assert "the token directory is not owned" in str(e.value)


def test_a_token_with_a_nul_byte_is_refused(tmp_path):
    put(tmp_path, b"FAKE-to\x00ken\n")
    with pytest.raises(TokenFileError, match="NUL"):
        read_token_file(tmp_path, "acme")


def test_a_file_with_another_hard_link_is_refused(tmp_path):
    p = put(tmp_path, b"FAKE-token")
    os.link(p, tmp_path / "other-name")
    assert p.stat().st_nlink == 2
    with pytest.raises(TokenFileError, match="link"):
        read_token_file(tmp_path, "acme")


# The file rule of the deny list -------------------------------------------------------------------------------

def rules(paths):
    _, settings = sandbox_settings(tuple(paths))
    return json.loads(settings)["permissions"]["deny"]


def test_a_file_gets_a_rule_without_a_glob(tmp_path):
    f = tmp_path / "id_deploy"
    f.write_text("k")
    assert rules([str(f)]) == [f"Read(/{f})"]


def test_a_directory_gets_a_rule_with_the_glob(tmp_path):
    d = tmp_path / "forge"
    d.mkdir()
    assert rules([str(d)]) == [f"Read(/{d}/**)"]


def test_a_path_that_does_not_exist_yet_gets_both_rules(tmp_path):
    p = tmp_path / "later"
    assert rules([str(p)]) == [f"Read(/{p})", f"Read(/{p}/**)"]


def test_a_mixed_list_gets_the_right_rule_for_each(tmp_path):
    f, d = tmp_path / "f", tmp_path / "d"
    f.write_text("x")
    d.mkdir()
    assert rules([str(f), str(d)]) == [f"Read(/{f})", f"Read(/{d}/**)"]


# owner/repo ---------------------------------------------------------------------------------------------------

def section(tmp_path):
    write_token(tmp_path, "acme")
    return {"kind": "github", "host": "github.com", "token": "acme", "approved": {"by": "Owner", "at": "2026-12-18"}}


@pytest.mark.parametrize("path", ["../x", "o/..", "./..", ".x/y", "o/.y", "./x", "o/."])
def test_an_owner_repo_with_a_dot_part_is_refused(tmp_path, path):
    _, _, problem = forge_config._check(section(tmp_path), {"remote": f"git@github.com:{path}.git", "key": "~/k"}, tmp_path)
    assert problem and "owner/repo" in problem


@pytest.mark.parametrize("path", ["o/r", "acme/my.repo", "a-b/c_d", "o/r.js"])
def test_a_plain_owner_repo_is_accepted(tmp_path, path):
    cfg, _, problem = forge_config._check(section(tmp_path), {"remote": f"git@github.com:{path}.git", "key": "~/k"}, tmp_path)
    assert problem is None and cfg is not None and cfg.owner_repo == path


# The deploy key path ------------------------------------------------------------------------------------------

def test_a_relative_push_key_is_refused(tmp_path):
    _, _, problem = forge_config._check(section(tmp_path), {"remote": "git@github.com:o/r.git", "key": "keys/deploy"}, tmp_path)
    assert problem and "key" in problem and "absolute" in problem


@pytest.mark.parametrize("key", ["/keys/deploy", "~/keys/deploy"])
def test_an_absolute_push_key_is_accepted(tmp_path, key):
    _, _, problem = forge_config._check(section(tmp_path), {"remote": "git@github.com:o/r.git", "key": key}, tmp_path)
    assert problem is None


def test_the_deny_list_hides_a_relative_key_wherever_it_could_be_meant(tmp_path, monkeypatch):
    import yaml

    from moshpit.runs.manager import _deploy_keys
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "integrations.yaml").write_text(yaml.safe_dump({"p": {"push": {"remote": "git@github.com:o/r.git", "key": "keys/deploy"}}}))
    for base in ("data", "cwd"):
        (tmp_path / base / "keys").mkdir(parents=True)
        (tmp_path / base / "keys" / "deploy").write_text("x")
    monkeypatch.chdir(tmp_path / "cwd")
    hidden = _deploy_keys(None, tmp_path / "data")
    assert {(tmp_path / b / "keys" / "deploy").resolve() for b in ("data", "cwd")} <= set(hidden)
