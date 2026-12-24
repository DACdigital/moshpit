"""What moshpit's git calls take from the environment and the user's global config of the process that runs moshpit."""

import os

import pytest

from moshpit import cli, gitsafe
from moshpit.flow import gitio
from moshpit.gates.errors import GateError
from moshpit.gitsafe import host_env
from moshpit.privacy import git_env
from tests.conftest import init_repo, run_git


def state(repo):
    return run_git(repo, "for-each-ref"), run_git(repo, "status", "--porcelain"), (repo / ".git" / "index").read_bytes()


def test_the_repository_of_the_environment_is_not_touched(tmp_path, monkeypatch):
    other, repo = init_repo(tmp_path / "other"), init_repo(tmp_path / "repo")
    before = state(other)
    with monkeypatch.context() as m:
        m.setenv("GIT_DIR", str(other / ".git"))
        m.setenv("GIT_INDEX_FILE", str(other / ".git" / "index"))
        assert cli.main(["init", str(repo), "--db", str(tmp_path / "state" / "db.sqlite")]) == 0
        gitio.git(repo, "switch", "-q", "-c", "side")
        (repo / "f").write_text("f\n")
        assert gitio.commit_paths(repo, ["f"], "f")
        gitio.git(repo, "switch", "-q", "main")
        gitio.git(repo, *gitio.identity_args(repo), "merge", "-q", "--no-ff", "-m", "merge", "side")
    assert state(other) == before
    assert run_git(repo, "show", "main:f") == "f"


def test_of_the_global_config_only_what_a_call_needs_is_read(tmp_path, monkeypatch):
    home, repo = tmp_path / "home", init_repo(tmp_path / "repo")
    home.mkdir()
    (home / "ignored").write_text("*.local\n")
    (home / ".gitconfig").write_text(
        f"[core]\n\texcludesFile = {home / 'ignored'}\n\tautocrlf = input\n\tpager = less\n"
        "[safe]\n\tdirectory = /a\n\tdirectory = /b\n[alias]\n\tx = !true\n[merge \"m\"]\n\tdriver = true\n"
        '[filter "lfs"]\n\tclean = git-lfs clean -- %f\n\tsmudge = sh -c true\n\trequired = true\n')
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    run_git(repo, "config", "safe.directory", "/own")  # git ignores it there; passed on, it would count
    env = host_env(repo)
    assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    kept = [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(int(env["GIT_CONFIG_COUNT"]))]
    assert kept == [("core.excludesfile", str(home / "ignored")), ("core.autocrlf", "input"),
                    ("safe.directory", "/a"), ("safe.directory", "/b"),
                    ("filter.lfs.clean", "git-lfs clean -- %f"), ("filter.lfs.required", "true")]
    (repo / "x.local").write_text("x\n")
    assert gitio.git(repo, "status", "--porcelain").stdout == ""
    assert gitio.git(repo, "config", "--get", "alias.x", check=False).returncode == 1


# The two ways moshpit calls git on a project: `host_env` and `pinned` build the env.
CALLS = {"gitio": gitio.git, "gitsafe": gitsafe.run}


@pytest.fixture
def users_config(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    return lambda text: (home / ".gitconfig").write_text(text)


@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS)
@pytest.mark.parametrize("key,mine,projects", [
    ("core.autocrlf", "input", "false"), ("core.eol", "crlf", "lf"), ("core.safecrlf", "true", "false"),
    ("core.excludesfile", "/mine", "/projects"), ("filter.lfs.clean", "git-lfs clean -- %f", "git-lfs clean -- %f"),
    ("filter.lfs.smudge", "git-lfs smudge -- %f", "git-lfs smudge --skip -- %f"),
    ("filter.lfs.process", "git-lfs filter-process", "git-lfs filter-process --skip"),
    ("filter.lfs.required", "true", "false")])
def test_what_the_project_sets_beats_the_global_config(tmp_path, users_config, call, key, mine, projects):
    repo = init_repo(tmp_path / "repo")
    section, _, name = key.rpartition(".")
    header = '[filter "lfs"]' if section == "filter.lfs" else f"[{section}]"
    users_config(f"{header}\n\t{name} = {mine}\n")
    assert call(repo, "config", "--get", key).stdout.strip() == mine
    run_git(repo, "config", key, projects)
    assert call(repo, "config", "--show-scope", "--get", key).stdout.strip() == f"local\t{projects}"


@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS)
def test_a_global_key_without_a_value_stays_true(tmp_path, users_config, call):
    repo = init_repo(tmp_path / "repo")
    users_config("[core]\n\tautocrlf\n")
    assert call(repo, "config", "--type=bool", "--get", "core.autocrlf").stdout.strip() == "true"


def test_a_commit_keeps_the_line_endings_the_project_asks_for(tmp_path, users_config):
    repo = init_repo(tmp_path / "repo")
    users_config("[core]\n\tautocrlf = input\n")
    run_git(repo, "config", "core.autocrlf", "false")
    (repo / "w.txt").write_bytes(b"a\r\nb\r\n")
    assert gitio.commit_paths(repo, ["w.txt"], "w")
    assert gitio.git_bytes(repo, "cat-file", "blob", "HEAD:w.txt").stdout == b"a\r\nb\r\n"


@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS)
@pytest.mark.parametrize("mine", ["", "[safe]\n\tdirectory = /a\n"], ids=["nothing kept", "one kept"])
def test_entries_that_the_env_already_has_stay(tmp_path, users_config, monkeypatch, call, mine):
    repo = init_repo(tmp_path / "repo")
    users_config(mine)
    run_git(repo, "config", "lfs.url", "https://projects.invalid")
    monkeypatch.setattr(gitsafe, "git_env", lambda: {**git_env(), "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "lfs.url",
                                                     "GIT_CONFIG_VALUE_0": "file:///dev/null"})
    assert call(repo, "config", "--get", "lfs.url").stdout.strip() == "file:///dev/null"
    assert call(repo, "config", "--get-all", "safe.directory", check=False).stdout.split() == (["/a"] if mine else [])


def test_the_config_file_of_the_environment_does_not_hide_the_projects_own(tmp_path, monkeypatch):
    repo = init_repo(tmp_path / "repo")
    run_git(repo, "config", "filter.x.clean", "true")
    (tmp_path / "empty").write_text("")
    monkeypatch.setenv("GIT_CONFIG", str(tmp_path / "empty"))
    assert "GIT_CONFIG" not in git_env() and os.environ["GIT_CONFIG"]
    with pytest.raises(GateError):
        gitio.git(repo, "status")
