"""What moshpit's git calls take from the environment and the user's global config of the process that runs moshpit."""

from moshpit import cli
from moshpit.flow import gitio
from moshpit.gitsafe import host_env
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
