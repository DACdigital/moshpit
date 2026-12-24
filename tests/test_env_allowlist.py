"""A child that runs project or agent-written code gets a fixed, allow-listed env, built from scratch.

The process env holds fake secrets here. Every site is run for real, and the env its child sees must be a subset of
the allow list of that site. A name that is not on the list never reaches the child, whatever its prefix."""

import asyncio
import os
import sys

import pytest

from moshpit.flow import acceptance, checks, deps, mobilecheck, render
from moshpit.workers import claude
from moshpit.workers.claude import Seat, clean_env
from tests.command_store import set_command
from tests.conftest import bind_rw, run_git
from tests.test_forge_env_sites import SandboxSpy

FAKES = {"SSH_AUTH_SOCK": "/FAKE-ssh-sock", "GIT_DIR": "/FAKE-git-dir", "GIT_ASKPASS": "/FAKE-askpass","GITHUB_TOKEN": "FAKE-github-token",
         "GH_TOKEN": "FAKE-gh-token", "AWS_SECRET_ACCESS_KEY": "FAKE-aws-secret", "GOOGLE_API_KEY": "FAKE-google",
         "MOSHPIT_FORGE_X": "FAKE-forge", "NPM_TOKEN": "FAKE-npm", "ANTHROPIC_API_KEY": "FAKE-anthropic"}

BASE = {"PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TERM"}
PROJECT = BASE | {"VIRTUAL_ENV", "UV_CACHE_DIR", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME"}
ACCEPTANCE = PROJECT | {"MOSHPIT_ITEM", "MOSHPIT_RESULTS", "MOSHPIT_EVIDENCE_DIR", "MOSHPIT_VIEWPORTS", "MOSHPIT_VIEWPORT_SIZES"}
CHECKER = BASE | {"PYTHONPATH"}
# moshpit sets the git safe.bareRepository config and the bash working-dir switch itself (never from the parent env)
AGENT = BASE | {"CLAUDE_CONFIG_DIR", "ENABLE_CLAUDEAI_MCP_SERVERS", "CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR",
                "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0", "GIT_CONFIG_NOSYSTEM"}


@pytest.fixture
def fakes(request, monkeypatch):
    """Set after the repo is made. A fake GIT_DIR would break the git calls of a test that has a repo, so such a
    test gets the other fake GIT_* name only. No locale in the parent, as in a bare container: a python child in the
    C locale sets LC_CTYPE in its own env (PEP 538), so every row checks that case on every host."""
    for k in ("LANG", "LC_ALL", "LC_CTYPE"):
        monkeypatch.delenv(k, raising=False)
    has_git = "repo" in request.fixturenames or "conn" in request.fixturenames
    for k, v in FAKES.items():
        if not (has_git and k == "GIT_DIR"):
            monkeypatch.setenv(k, v)


@pytest.fixture
def repo(repo, fakes):
    return repo


@pytest.fixture
def conn(conn, fakes):
    return conn


def assert_allowed(env, allowed):
    names = set(env)
    assert names <= allowed, f"not on the allow list: {sorted(names - allowed)}"
    text = "\n".join(f"{k}={v}" for k, v in env.items())
    for fake in FAKES.values():
        assert fake not in text


def parse(text):
    """The env a child printed, without the names its own shell adds."""
    pairs = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    return {k: v for k, v in pairs.items() if k not in ("PWD", "OLDPWD", "SHLVL", "_")}


def test_the_test_command_gets_the_project_allow_list(conn, repo, tmp_path):
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p', 'u', 'P', '/r', 't')")
    set_command(conn, "test", "env", pid="p")
    run_git(repo, "branch", "task/T-1")  # the checks pin the task branch's commit
    out = checks.run_checks(conn, None, {"id": "p", "repo_path": str(repo)},
                            {"id": "T-1", "worktree_path": str(repo), "branch": "task/T-1"}, tmp_path)
    assert out and out[0]["outcome"] == "pass"
    log = next((tmp_path / "tests" / "T-1").glob("*-tests.log")).read_text()
    assert_allowed(parse(log), PROJECT)


def test_the_merge_check_command_gets_the_project_allow_list(repo, tmp_path, monkeypatch):
    bind_rw(monkeypatch, tmp_path)  # the env file is written outside the sandbox's private /tmp
    run_git(repo, "switch", "-q", "-c", "task/T-1")
    (repo / "f.txt").write_text("x")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "f")
    run_git(repo, "switch", "-q", "main")
    wt = tmp_path / "wt" / "T-1"
    wt.mkdir(parents=True)
    project = {"repo_path": str(repo), "main_branch": "main"}
    out = checks.merged_with_main(project, {"id": "T-1", "branch": "task/T-1", "worktree_path": str(wt)},
                                  test=["sh", "-c", f"env > {tmp_path}/merge.env"], timeout=30)
    assert out["ok"], out
    assert_allowed(parse((tmp_path / "merge.env").read_text()), PROJECT)


def test_the_acceptance_command_gets_the_acceptance_allow_list(tmp_path, fakes):
    wt = tmp_path / "wt"
    wt.mkdir()
    spec = {"item": "a", "command": ["sh", "-c", "env > acceptance.env"], "pid": "demo", "scenarios": [{"id": "S1"}]}
    acceptance.run({}, spec, wt, tmp_path / "data", task_id="T-1", commit=None, timeout=20)
    assert_allowed(parse((wt / "acceptance.env").read_text()), ACCEPTANCE)


@pytest.mark.parametrize("lang", [None, "en_US.UTF-8"], ids=["c-locale", "lang-set"])
def test_the_mobile_start_command_gets_the_project_allow_list(tmp_path, monkeypatch, fakes, real_home, lang):
    """The start command is started by the checker, a python inside the sandbox: its env is still the project list,
    with or without a locale in moshpit's env."""
    if lang:
        monkeypatch.setenv("LANG", lang)
    bind_rw(monkeypatch, tmp_path)  # the env file is written outside the sandbox's private /tmp
    monkeypatch.setattr(mobilecheck, "find_chrome", lambda: "/bin/true")
    spec = {"start": ["sh", "-c", f"env > {tmp_path}/mobile.env; exit 1"], "config": {"url": "http://127.0.0.1:{port}/"}, "viewports": ["phone"]}
    mobilecheck.run_project(spec, tmp_path)
    assert_allowed(parse((tmp_path / "mobile.env").read_text()), PROJECT)


def test_the_mobile_checker_gets_its_own_allow_list(tmp_path, monkeypatch, fakes):
    monkeypatch.setattr(mobilecheck, "find_chrome", lambda: "/bin/true")
    spec = {"start": [sys.executable, "-m", "http.server", "{port}", "--bind", "127.0.0.1"],
            "config": {"url": "http://127.0.0.1:{port}/"}, "viewports": ["phone"]}
    spy = SandboxSpy(monkeypatch)
    mobilecheck.run_project(spec, tmp_path, timeout=30)
    envs = [env for argv, env in spy.calls if "moshpit.flow.mobilecheck" in " ".join(argv)]
    assert envs
    for env in envs:  # the host side of the checker: the sandbox clears the rest (--clearenv) and sets its own few names
        assert env is not None
        assert_allowed(env, CHECKER)


def test_the_dependency_install_gets_the_project_allow_list(tmp_path, monkeypatch, fakes):
    """The install runs through the sandbox runner, which builds the env from scratch; the site adds no variables of its
    own. (Spied at the runner call: a user-mode network may be missing here.)"""
    from moshpit import sandbox
    seen: list[dict] = []

    def spy(cmd, **kw):
        seen.append(dict(kw.get("env") or {}))
        return sandbox.RunResult(0, "ok")

    monkeypatch.setattr(sandbox, "run_project_command", spy)
    monkeypatch.setattr(sandbox, "network_refusal", lambda: None)  # the plumbing, as if the network were on
    asyncio.run(deps.install(str(tmp_path), "pkg", "1.0"))
    assert seen
    for env in seen:
        assert_allowed(env, PROJECT)


def test_the_render_child_gets_the_base_allow_list(tmp_path, monkeypatch, fakes, real_toolchain):
    bind_rw(monkeypatch, tmp_path)  # the env file is written outside the sandbox's private /tmp
    dump = tmp_path / "chrome.env"
    fake = tmp_path / "chrome"
    fake.write_text(f"#!/bin/sh\nenv > {dump}\n")
    fake.chmod(0o755)
    monkeypatch.setenv("MOSHPIT_CHROME", str(fake))
    html = tmp_path / "a.html"
    html.write_text("<p>x</p>")
    with pytest.raises(render.RenderError):  # the fake draws no picture
        render.render_png(html.parent, (), html.name, "a.png")
    assert_allowed(parse(dump.read_text()), BASE)


def test_the_agent_env_is_an_allow_list(fakes):
    assert_allowed(clean_env(dict(os.environ), Seat("u", "/seat")), AGENT)
    assert_allowed(clean_env(dict(os.environ)), AGENT)


def test_the_agent_launch_names_only_the_allow_list(fakes):
    """The CLI is started by the wrapper with these names only (the child itself is run in test_env_no_mutation)."""
    cli_path, env = claude.cli_launch(clean_env(os.environ, Seat("u", "/seat")))
    assert cli_path.endswith("cli_env.sh")
    keep = set(env["MOSHPIT_CHILD_KEEP"].split())
    assert keep <= AGENT | set(claude.SDK_NAMES)
    assert_allowed({k: v for k, v in env.items() if not k.startswith("MOSHPIT_CHILD_")}, AGENT)
    assert os.environ["GITHUB_TOKEN"] == FAKES["GITHUB_TOKEN"]  # never changed


def test_the_agent_env_keeps_the_seat_dir_and_the_extra_path(monkeypatch):
    monkeypatch.setenv("MOSHPIT_EXTRA_PATH", "/opt/tools/bin")
    env = clean_env({"PATH": "/usr/bin", "HOME": "/h", "CLAUDE_CONFIG_DIR": "/parent", "SOME_OTHER_NAME": "x"}, Seat("u", "/seat"))
    assert "SOME_OTHER_NAME" not in env  # a name that is not on the list is dropped, whatever it is
    assert env["CLAUDE_CONFIG_DIR"] == "/seat" and env["PATH"] == "/opt/tools/bin:/usr/bin" and env["HOME"] == "/h"
    assert claude.extra_path() == "/opt/tools/bin"


@pytest.mark.parametrize("name", ["SSH_AUTH_SOCK", "GIT_DIR", "GH_TOKEN", "GITHUB_TOKEN", "GITLAB_TOKEN", "AWS_SECRET_ACCESS_KEY",
                                  "GOOGLE_API_KEY", "AZURE_CLIENT_SECRET", "MOSHPIT_FORGE_X", "NPM_TOKEN", "SOME_API_KEY"])
def test_a_secret_name_is_refused_even_when_asked_for(name):
    from moshpit import privacy
    with pytest.raises(ValueError):
        privacy.minimal_env({name: "FAKE"}, extra=(name,))
