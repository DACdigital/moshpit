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
from moshpit.integrations import push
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


class SandboxSpy:
    """Records (argv, env) of every process the sandbox runner starts (project commands run through it, not through
    subprocess.run at the site), then runs the real call. The runner's env is built from scratch and the child sees
    only what bwrap sets, so a clean run shows the token in neither the host env nor the bwrap argv."""

    def __init__(self, monkeypatch):
        from moshpit import sandbox
        self.calls: list[tuple[list[str], dict | None]] = []
        real = sandbox._run_group

        def call(argv, **kw):
            self.calls.append((list(argv), kw.get("env")))
            return real(argv, **kw)

        monkeypatch.setattr(sandbox, "_run_group", call)

    def assert_clean(self, word):
        envs = [(a, e) for a, e in self.calls if word in " ".join(a)]
        assert envs, "the site was not reached"
        for argv, env in envs:
            assert env is not None, "no env= given: the child inherits the process env"
            assert VAR not in env and SECRET not in "".join(env.values())
            assert VAR not in " ".join(argv) and SECRET not in " ".join(argv)


def is_git(argv):
    return isinstance(argv, list) and argv[:1] == ["git"]


def test_git_env_drops_forge_variables_and_identity_ones():
    env = privacy.git_env({"PATH": "/bin", VAR: SECRET, "MOSHPIT_FORGE_OTHER": "FAKE", "GIT_AUTHOR_NAME": "n"})
    assert env == {"PATH": "/bin", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_LITERAL_PATHSPECS": "1",
                   "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "", "MOSHPIT_OFF": "false",
                   "MOSHPIT_DIRTY": "dirty", "GIT_CONFIG_GLOBAL": "/dev/null", **privacy.NO_LFS_DOWNLOAD,
                   "GIT_SSH_COMMAND": "/bin/false"}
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
    project = {"repo_path": str(repo), "main_branch": "main"}
    task = {"id": "T-1", "branch": "task/T-1", "worktree_path": str(wt)}
    spy = SandboxSpy(monkeypatch)
    out = checks.merged_with_main(project, task, test=["echo", "MARK-merge-tests"], timeout=30)
    assert out["ok"], out
    spy.assert_clean("MARK-merge-tests")


def test_the_acceptance_command_gets_a_clean_env(tmp_path, monkeypatch):
    wt = tmp_path / "wt"
    wt.mkdir()
    spec = {"item": "a", "command": ["echo", "MARK-acceptance", "{item}"], "pid": "demo", "scenarios": [{"id": "S1"}]}
    spy = SandboxSpy(monkeypatch)
    acceptance.run({}, spec, wt, tmp_path / "data", task_id="T-1", commit=None, timeout=20)
    spy.assert_clean("MARK-acceptance")


def test_the_mobile_start_command_gets_a_clean_env(tmp_path, monkeypatch):
    monkeypatch.setattr(mobilecheck, "find_chrome", lambda: "/bin/true")
    spec = {"start": ["sh", "-c", "echo MARK-start; exit 1"], "config": {"url": "http://127.0.0.1:{port}/"},
            "viewports": ["phone"]}
    spy = SandboxSpy(monkeypatch)
    mobilecheck.run_project(spec, tmp_path)
    spy.assert_clean("MARK-start")


def test_the_mobile_checker_gets_a_clean_env(tmp_path, monkeypatch):
    monkeypatch.setattr(mobilecheck, "find_chrome", lambda: "/bin/true")
    spec = {"start": ["sh", "-c", f"{sys.executable} -m http.server {{port}} --bind 127.0.0.1 # MARK-serve"],
            "config": {"url": "http://127.0.0.1:{port}/"}, "viewports": ["phone"]}
    spy = SandboxSpy(monkeypatch)
    mobilecheck.run_project(spec, tmp_path, timeout=30)
    spy.assert_clean("moshpit.flow.mobilecheck")  # the checker; it starts the app (MARK-serve) from inside the sandbox


def test_the_dependency_install_gets_a_clean_env(tmp_path, monkeypatch):
    """The install goes through the sandbox runner, which builds the env from scratch. The site passes no extras, and
    nothing in the command line carries the token. (Spied at the runner call: a user-mode network may be missing here.)"""
    from moshpit import sandbox
    seen: list[tuple] = []

    def spy(cmd, **kw):
        seen.append((cmd, kw.get("env")))
        return sandbox.RunResult(0, "ok")

    monkeypatch.setattr(sandbox, "run_project_command", spy)
    monkeypatch.setattr(sandbox, "network_refusal", lambda: None)  # the plumbing, as if the network were on
    asyncio.run(deps.install(str(tmp_path), "pkg", "1.0"))
    assert seen
    for cmd, env in seen:
        assert not env and SECRET not in " ".join(cmd)


