"""What the Bash of an agent run may read: the system folders, its own folders and the tools of moshpit's list. The real
CLI, real bubblewrap and socat, a fake model, a fake home with planted files. These tests fail, and do not skip, on a
machine without the sandbox tools."""

import asyncio
import json
import os
import shlex
import shutil
import tempfile
from pathlib import Path

import pytest
from claude_agent_sdk import ClaudeSDKClient

from moshpit import sandbox
from moshpit.runs.manager import RunError, bash_hint, deny_read
from moshpit.workers import claude
from moshpit.workers.base import Decision, RunSpec, Seat
from moshpit.workers.claude import ClaudeAdapter, SandboxUnavailable, resolve_cli, stage_wrapper
from tests import fake_model
from tests.conftest import init_repo, run_git
from tests.fakes import FakeSDK
from tests.run_env import Env
from tests.test_runs import hang_behavior, run
from tests.test_tool_paths import node_install, on_path

PLANTED = "FAKE-PLANTED-4711"


class Place:
    def __init__(self, top: Path):
        self.top, self.home, self.repo = top, top / "home", top / "home" / "proj"
        self.home.mkdir()
        init_repo(self.repo)
        for key in ("name", "email"):
            run_git(self.repo, "config", f"user.{key}", "p@example.invalid")
        self.wt, self.other = self.repo / ".worktrees" / "T-1", self.repo / ".worktrees" / "T-2"
        for wt in (self.wt, self.other):
            run_git(self.repo, "worktree", "add", "-q", "-b", f"task/{wt.name}", str(wt), "main")
        self.own, self.cache = top / "data-scratch" / "run-1", top / "data-uv-cache" / "task-1"
        for folder in (self.own, self.cache, top / "config"):
            folder.mkdir(parents=True)

    def plant(self, *names: str) -> list[Path]:
        for path in (paths := [self.top / n for n in names]):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(PLANTED)
        return paths

    def spec(self, **kw) -> RunSpec:
        return RunSpec(**{
            "run_id": "r", "agent_id": "a", "workdir": str(self.wt), "system_append": "", "model": "haiku",
            "mode": "build", "prompt": "go", "allowed_tools": ["Bash"], "repo": str(self.repo),
            "seat": Seat("test", str(self.top / "config")), "scratch": str(self.own), "uv_cache": str(self.cache),
            "closed_roots": (str(self.cache.parent),), **kw})

    def run(self, *commands, **kw) -> str:
        """One run of the real CLI: the whole result of every command."""
        async def go(url):
            env = {"ANTHROPIC_BASE_URL": url, "ANTHROPIC_API_KEY": "fake-key",
                   "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
            # The suite refuses the default SDK client because a session costs money and needs a seat; this has neither.
            adapter = ClaudeAdapter(lambda options: ClaudeSDKClient(options))
            handle = await adapter.start(self.spec(env=env, **kw))
            async with asyncio.timeout(90):
                async for event in adapter.events(handle):
                    if event.kind == "permission_request":
                        await adapter.answer(handle, event.data["request_id"], Decision(True))
                    if event.kind == "turn_end":
                        await adapter.stop(handle)

        results: list = []
        with fake_model.serve(list(commands), results) as url:
            asyncio.run(go(url))
        return "\n".join(map(str, results))


@pytest.fixture
def place(monkeypatch):
    # Outside /dev/shm: the CLI's sandbox mounts its own /dev. A short path: the CLI makes a socket in the TMPDIR.
    with tempfile.TemporaryDirectory(dir="/tmp") as top:
        p = Place(Path(top))
        monkeypatch.setenv("HOME", str(p.home))
        monkeypatch.setenv("MOSHPIT_DB", str(p.top / "data" / "moshpit.db"))
        monkeypatch.setattr(claude, "resolve_cli", resolve_cli)  # the suite points it at a fake path
        stage_wrapper(p.top / "data")
        yield p


def test_bash_sees_no_planted_file_outside_its_own_folders(place):
    planted = place.plant(
        "home/.config/tool/token", "home/.unlisted", "home/Documents/notes", "home/proj/local.env",
        "home/proj/.worktrees/T-2/new.txt", "data-scratch/run-2/file", "data-uv-cache/task-2/file", "elsewhere/file")
    (place.wt / "link").symlink_to(place.home / "Documents")
    reads = "; ".join(f"cat '{p}'" for p in planted)
    parts = f"a={place.home}/Docu; b=ments/notes; cat \"$a$b\"; cat link/notes"
    said = place.run(f"({reads}) 2>&1; true", f"({parts}) 2>&1; true", "cat README.md")
    assert "hello" in said and PLANTED not in said


def own_node(place) -> Path:
    """The real node and npm of this machine, copied to where nvm puts them: the bin folder."""
    prefix = place.home / ".nvm" / "versions" / "node" / "v20.1.0"
    npm = prefix / "lib" / "node_modules" / "npm"
    shutil.copytree(Path(shutil.which("npm")).resolve().parents[1], npm, symlinks=True)
    (prefix / "bin").mkdir()
    shutil.copy(Path(shutil.which("node")).resolve(), prefix / "bin" / "node")
    (prefix / "bin" / "npm").symlink_to(npm / "bin" / "npm-cli.js")
    return prefix / "bin"


def test_a_build_role_commits_and_runs_the_usual_tools(place, monkeypatch):
    node = own_node(place)
    monkeypatch.setenv("PATH", f"{node}:{os.environ['PATH']}")
    place.run("echo new > new.txt && git add new.txt && git commit -qm second",
              f"test $(command -v node) = {node}/node && test $(command -v npm) = {node}/npm && echo own > ran",
              "for t in python3 node npm uv; do $t --version >/dev/null && echo $t >> ran; done",
              "touch $TMPDIR/x $UV_CACHE_DIR/x && echo wrote >> ran")
    assert run_git(place.wt, "log", "-1", "--format=%s").strip() == "second"
    assert (place.wt / "ran").read_text().split() == ["own", "python3", "node", "npm", "uv", "wrote"]


def test_a_read_only_role_reads_its_project_and_nothing_else(place):
    place.plant("home/proj/local.env")
    said = place.run("git status --short --branch", f"cat {place.wt}/README.md", mode="plan")
    assert "## task/T-1" in said and "hello" in said
    options = ClaudeAdapter(FakeSDK()).build_options(claude._Session(place.spec(mode="plan"), "s"))
    readable = options.sandbox["filesystem"]["allowRead"]
    assert options.env["CLAUDE_CODE_SHELL"] in readable and str(place.repo) not in readable


def test_a_denied_path_inside_an_open_folder_stays_closed(place, monkeypatch):
    prefix = place.home / ".nvm" / "versions" / "node" / "v20.1.0"
    monkeypatch.setenv("PATH", f"{node_install(prefix)}:{os.environ['PATH']}")
    modules = prefix / "lib" / "node_modules"
    hidden = modules / "@anthropic-ai"
    place.plant(f"{hidden}/cli.js", "home/proj/.env")

    def read(*parts):  # the path is built at run time: the check of the command text does not see it
        return f"python3 -c \"print(open(''.join({list(map(str, parts))})).read())\""
    said = place.run(read(modules, "/npm/bin/npm-cli.js"), read(modules, "/@anth", "ropic-ai/cli.js"), read(".e", "nv"),
                               ("Read", {"file_path": str(place.repo / ".env")}),
                               workdir=str(place.repo), deny_read=(str(hidden), str(place.repo / ".env")))
    assert "echo fake-npm" in said and PLANTED not in said


@pytest.mark.parametrize("folder", ["app/[id]", "app/a*b", "app/a?b", "app/{a,b}", "app/(group)", "app/a\\b", "app/!x y"])
def test_a_denied_file_in_a_folder_with_pattern_characters_stays_closed(place, folder):
    secret, seen = place.plant(f"home/proj/{folder}/.env", f"home/proj/{folder}/seen")
    seen.write_text("SEEN-FILE")
    commands = ["python3 -c " + shlex.quote(f"print(open({str(seen.parent)!r} + {name}).read())")
                for name in ("'/se' + 'en'", "'/.e' + 'nv'")]
    said = place.run(*commands, ("Read", {"file_path": str(secret)}), workdir=str(place.repo), deny_read=(str(secret),))
    assert "SEEN-FILE" in said and PLANTED not in said


def test_the_network_helper_of_the_sandbox_is_open_wherever_it_is_installed(place, monkeypatch):
    real = place.top / "tools" / "socat-1"
    real.parent.mkdir()
    real.write_text("#!/bin/sh\n")
    real.chmod(0o755)
    (place.home / "bin").mkdir()
    (place.home / "bin" / "socat").symlink_to(real)
    monkeypatch.setenv("PATH", f"{place.home / 'bin'}:{os.environ['PATH']}")
    options = ClaudeAdapter(FakeSDK()).build_options(claude._Session(place.spec(), "s"))
    assert str(real.resolve()) in options.sandbox["filesystem"]["allowRead"]


@pytest.mark.parametrize("folder", ["home", ".", "/", "home/.ssh", "home/.ssh/sub", "link-to-home"])
def test_no_run_starts_in_a_folder_that_opens_home_or_a_secret(place, folder):
    (place.home / ".ssh" / "sub").mkdir(parents=True)
    (place.top / "link-to-home").symlink_to(place.home)
    sdk = FakeSDK()
    for opened in ({"workdir": str(place.top / folder)}, {"uv_cache": str(place.top / folder)}):
        with pytest.raises(SandboxUnavailable) as refused:
            asyncio.run(ClaudeAdapter(sdk).start(place.spec(deny_read=(str(place.home / ".ssh"),), **opened)))
        assert str(place.top) not in str(refused.value)
    assert not sdk.clients


@pytest.mark.parametrize(("folder", "listed"), [
    ("home/bin", True), ("home/.ssh/bin", False), ("home/proj/.venv/bin", False)])
def test_a_tool_in_a_secret_or_in_the_main_checkout_is_not_opened(place, monkeypatch, folder, listed):
    (place.home / ".ssh").mkdir()
    uv = place.top / folder / "uv"
    uv.parent.mkdir(parents=True)
    uv.write_text("#!/bin/sh\n")
    uv.chmod(0o755)
    on_path(monkeypatch, uv.parent)
    paths = sandbox.run_read_paths(str(place.wt), [], [str(place.home / ".ssh")], str(place.repo))
    assert (str(uv) in paths) is listed


# What a run start adds ------------------------------------------------------------------------


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    yield e
    e.close()


def started(env, start) -> dict:
    """The options of the run that `start` gives."""
    async def go():
        r = await start()
        await env.until(lambda: env.run(r["id"])["status"] != "running" or env.sdk.clients)
        await env.mgr.kill_all()
        await env.until(lambda: not env.mgr.live)
    run(go())
    return env.client().options


def ignored_env_files(repo: Path) -> None:
    (repo / ".gitignore").write_text("*.env\n.env.*\n!.env.example\n")
    for name in (".env", ".env.example", "app/.env.local", "app/settings.env", "app/.env.\udcff"):
        (repo / name).parent.mkdir(exist_ok=True)
        (repo / name).write_text(PLANTED)


def test_a_run_in_the_main_checkout_may_not_read_its_ignored_env_files(env):
    ignored_env_files(env.repo)
    env.sdk.behavior = hang_behavior()
    rules = json.loads(started(env, lambda: env.mgr.start_lead("demo")).settings)["permissions"]["deny"]
    repo = env.repo.resolve()
    assert {f"Read(/{repo}/.env)", f"Read(/{repo}/app/.env.local)"} <= set(rules)
    assert not [r for r in rules if r.endswith((".env.example)", "settings.env)"))]


@pytest.mark.parametrize("broken", ["index", "linked .git"])
def test_no_run_starts_in_a_main_checkout_whose_env_files_cannot_be_listed(env, broken):
    async def go():
        with pytest.raises(RunError, match="ignored files"):
            await env.mgr.start_lead("demo")
    if broken == "index":
        (env.repo / ".git" / "index").write_bytes(b"not an index")
    else:
        (env.repo / ".git").rename(env.repo.parent / "moved.git")
        (env.repo / ".git").symlink_to(env.repo.parent / "moved.git")
    run(go())
    assert not env.sdk.clients


@pytest.mark.parametrize("locked", [False, True])
def test_a_run_start_gives_the_repo_an_identity_and_a_busy_config_does_not_stop_it(env, locked):
    assert "noreply.invalid" not in (env.repo / ".git" / "config").read_text()
    if locked:
        (env.repo / ".git" / "config.lock").write_text("")
    env.sdk.behavior = hang_behavior()
    tid = env.task()
    started(env, lambda: env.mgr.start_run("demo", "A-05", tid))
    config = (env.repo / ".git" / "config").read_text()
    assert ("demo-po@noreply.invalid" in config) is not locked


def test_every_claude_on_path_is_denied_with_its_package(env, monkeypatch, tmp_path):
    package = tmp_path / "node" / "lib" / "node_modules" / "@anthropic-ai"
    (package / "claude-code").mkdir(parents=True)
    one, two = tmp_path / "one", tmp_path / "node" / "bin"
    for folder in (one, two):
        folder.mkdir()
    for real in (one / "claude", package / "claude-code" / "claude"):
        real.write_text("#!/bin/sh\n")
        real.chmod(0o755)
    (two / "claude").symlink_to(package / "claude-code" / "claude")
    on_path(monkeypatch, one, two)
    project = dict(env.conn.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
    assert {str(one / "claude"), str(two / "claude"), str(package)} <= set(deny_read(env.conn, project, tmp_path / "data"))


def test_the_prompt_says_what_bash_sees_only_when_the_sandbox_is_on(monkeypatch):
    assert "home folder is hidden" in bash_hint(["Bash"]) and "a person can add" in bash_hint(["Read"])
    monkeypatch.setenv("MOSHPIT_BASH_SANDBOX", "0")
    assert "hidden" not in bash_hint(["Bash"])
