"""The forge token never reaches a child process: one test per subprocess site, and the helpers themselves.

Each test sets a fake token variable, calls the site for real, and reads the env the child was started with. Removing
`env=` at a site makes its test fail: a child that gets no env inherits the process one, with the token in it."""

import asyncio
import subprocess
import sys

import pytest

from moshpit import privacy
from moshpit.flow import acceptance, checks, deps, mobilecheck
from moshpit.gates import autonomy
from moshpit.integrations import forge, gitlab, push
from tests.conftest import run_git

VAR = "MOSHPIT_FORGE_FAKE_SITE"
SECRET = "FAKE-site-secret"


@pytest.fixture(autouse=True)
def token(monkeypatch):
    monkeypatch.setenv(VAR, SECRET)


class Spy:
    """Records (argv, env) of every subprocess.run and Popen call, then runs the real call."""

    def __init__(self, monkeypatch):
        self.calls: list[tuple[object, dict | None]] = []
        for name in ("run", "Popen"):
            monkeypatch.setattr(subprocess, name, self._wrap(getattr(subprocess, name)))

    def _wrap(self, real):
        def call(*args, **kw):
            self.calls.append((args[0] if args else kw.get("args"), kw.get("env")))
            return real(*args, **kw)
        return call

    def seen(self, match) -> list[dict | None]:
        return [env for argv, env in self.calls if match(argv)]

    def assert_clean(self, match):
        envs = self.seen(match)
        assert envs, "the site was not reached"
        for env in envs:
            assert env is not None, "no env= given: the child inherits the process env"
            assert VAR not in env and SECRET not in "".join(env.values())


def is_git(argv):
    return isinstance(argv, list) and argv[:1] == ["git"]


def shell_with(word):
    return lambda argv: isinstance(argv, str) and word in argv


def test_git_env_drops_forge_variables_and_identity_ones():
    env = privacy.git_env({"PATH": "/bin", VAR: SECRET, "MOSHPIT_FORGE_OTHER": "FAKE", "GIT_AUTHOR_NAME": "n"})
    assert env == {"PATH": "/bin", "GIT_NO_REPLACE_OBJECTS": "1"}
    assert VAR not in privacy.git_env()


def test_push_git_calls_without_an_env_get_a_clean_one(repo, monkeypatch):
    spy = Spy(monkeypatch)
    push._url_problem(repo, "x")
    push._git(repo, "rev-parse", "--verify", "HEAD")
    spy.assert_clean(is_git)


def test_push_helpers_env_drops_the_token(monkeypatch):
    assert VAR not in push._env({"key": "k"})


def test_the_autonomy_commit_and_rev_parse_get_a_clean_env(tmp_path, monkeypatch):
    from moshpit import template
    repo = tmp_path / "r"
    template.git_init(repo, "demo")
    (repo / ".moshpit").mkdir()
    (repo / ".moshpit" / "gates.yaml").write_text("autonomy: manual\n")
    spy = Spy(monkeypatch)
    assert autonomy._commit_gates_file(repo, "main", "lead")
    rev = spy.seen(lambda a: is_git(a) and "rev-parse" in a)
    assert rev
    spy.assert_clean(is_git)


def _branch(repo):
    run_git(repo, "switch", "-q", "-c", "task/T-1")
    (repo / "f.txt").write_text("x")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "f")
    run_git(repo, "switch", "-q", "main")


def test_the_merge_check_test_command_gets_a_clean_env(repo, tmp_path, monkeypatch):
    _branch(repo)
    wt = tmp_path / "wt" / "T-1"
    wt.mkdir(parents=True)
    project = {"repo_path": str(repo), "main_branch": "main", "test_command": "echo MARK-merge-tests"}
    task = {"id": "T-1", "branch": "task/T-1", "worktree_path": str(wt)}
    spy = Spy(monkeypatch)
    out = checks.merged_with_main(project, task, timeout=30)
    assert out["ok"], out
    spy.assert_clean(shell_with("MARK-merge-tests"))


def test_the_acceptance_command_gets_a_clean_env(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    wt.mkdir()
    spec = {"item": "a", "command": "echo MARK-acceptance {item}", "pid": "demo", "scenarios": [{"id": "S1"}]}
    spy = Spy(monkeypatch)
    acceptance.run({}, spec, wt, tmp_path / "data", task_id="T-1", commit=None, timeout=20)
    spy.assert_clean(shell_with("MARK-acceptance"))


def test_the_mobile_start_command_gets_a_clean_env(tmp_path, monkeypatch):
    monkeypatch.setattr(mobilecheck, "find_chrome", lambda: "/bin/true")
    spec = {"config": {"start_command": "echo MARK-start; exit 1", "url": "http://127.0.0.1:{port}/"},
            "viewports": ["phone"]}
    spy = Spy(monkeypatch)
    mobilecheck.run_project(spec, tmp_path)
    spy.assert_clean(shell_with("MARK-start"))


def test_the_mobile_checker_gets_a_clean_env(tmp_path, monkeypatch):
    monkeypatch.setattr(mobilecheck, "find_chrome", lambda: "/bin/true")
    spec = {"config": {"start_command": f"{sys.executable} -m http.server {{port}} --bind 127.0.0.1 # MARK-serve",
                       "url": "http://127.0.0.1:{port}/"}, "viewports": ["phone"]}
    spy = Spy(monkeypatch)
    mobilecheck.run_project(spec, tmp_path, timeout=30)
    spy.assert_clean(shell_with("MARK-serve"))
    spy.assert_clean(lambda a: isinstance(a, list) and "moshpit.flow.mobilecheck" in a)


def test_the_dependency_install_gets_a_clean_env(tmp_path, monkeypatch):
    seen: list[dict | None] = []
    real = asyncio.create_subprocess_exec

    async def spy(*cmd, **kw):
        seen.append(kw.get("env"))
        return await real("true", cwd=kw.get("cwd"), stdout=kw.get("stdout"), stderr=kw.get("stderr"), env=kw.get("env"))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    asyncio.run(deps.install(str(tmp_path), "pkg", "1.0"))
    assert seen
    for env in seen:
        assert env is not None and VAR not in env


def test_the_review_post_runner_default_drops_the_token():
    r = forge.default_runner(["env"])
    assert r.returncode == 0 and "PATH=" in r.stdout
    assert VAR not in r.stdout and SECRET not in r.stdout


def test_an_env_given_to_the_default_runner_is_used_as_it_is():
    r = forge.default_runner(["env"], env={"ONLY": "FAKE-1"})
    assert r.stdout.strip() == "ONLY=FAKE-1"


@pytest.mark.parametrize("tool", ["gh", "glab"])
def test_the_github_and_gitlab_review_calls_get_a_clean_env(tool, tmp_path, monkeypatch):
    bin_dir, dump = tmp_path / "bin", tmp_path / "env.txt"
    bin_dir.mkdir()
    fake = bin_dir / tool
    fake.write_text(f"#!/bin/sh\nenv > {dump}\necho '{{}}'\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    if tool == "gh":
        forge.GitHub()._gh("api", "x")
    else:
        gitlab.GitLab()._glab("projects")
    text = dump.read_text()
    assert "PATH=" in text and VAR not in text and SECRET not in text
