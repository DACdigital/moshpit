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
from moshpit.worktree import WorktreeManager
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


def shared_node(place, on_the_path: str) -> tuple[Path, Path]:
    """Node and npm of this machine in a folder that holds other things too: that folder, and the PATH entry."""
    prefix = place.home / "shared"
    modules = prefix / "lib" / "node_modules"
    shutil.copytree(Path(shutil.which("npm")).resolve().parents[1], modules / "npm", symlinks=True)
    (prefix / "bin").mkdir()
    shutil.copy(Path(shutil.which("node")).resolve(), prefix / "bin" / "node")
    for name in ("npm", "npx"):
        (prefix / "bin" / name).symlink_to(f"../lib/node_modules/npm/bin/{name}-cli.js")
    bindir = prefix / "bin"
    if on_the_path == "links":
        bindir = place.home / "links"
        bindir.mkdir()
        (bindir / "node").symlink_to(prefix / "bin" / "node")
    return prefix, bindir


@pytest.mark.parametrize("on_the_path", ["the install folder", "links"])
def test_a_node_in_a_shared_folder_runs_without_opening_the_rest_of_it(place, monkeypatch, on_the_path):
    prefix, bindir = shared_node(place, on_the_path)
    script, = place.plant("home/shared/bin/deploy.sh")
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    links = f"{place.top}/data-node/*"
    said = place.run(f"for f in {links}/bwrap {links}/npm; do (echo x > $f) 2>/dev/null && echo WROTE; done; "
                     f"rm -f {links}/npx 2>/dev/null; true",
                     "for t in node npm npx; do $t --version >/dev/null && echo \"ran-$t\"; command -v $t; done",
                     f"cat {prefix}/bin/dep''loy.sh 2>&1; true")
    made, = (place.top / "data-node").iterdir()
    for name in ("node", "npm", "npx"):
        found = f"{prefix}/bin/node" if name == "node" else f"{made}/{name}"
        assert f"ran-{name}" in said and found in said, said  # this folder's node, not one of the system
    assert "WROTE" not in said and sorted(p.name for p in made.iterdir()) == ["npm", "npx"]
    listed = sandbox.run_read_paths(str(place.wt), [], [])
    assert PLANTED not in said and not any(script.is_relative_to(p) for p in listed), listed


@pytest.mark.parametrize("layout", ["a version folder", "the install folder", "links"])
def test_no_path_entry_of_a_run_is_in_a_folder_it_can_write(place, monkeypatch, layout):
    if layout == "a version folder":
        bindir = node_install(place.home / ".nvm" / "versions" / "node" / "v20.1.0")
    else:
        prefix, bindir = shared_node(place, layout)
    monkeypatch.setenv("PATH", f"{bindir}:/usr/bin:/bin")
    options = ClaudeAdapter(FakeSDK()).build_options(claude._Session(place.spec(), "s"))
    writable = [Path(p) for p in (*options.sandbox["filesystem"]["allowWrite"], str(place.wt))]
    entries = [Path(os.path.realpath(d)) for d in options.env["PATH"].split(":") if d.startswith("/")]
    assert entries and not [d for d in entries for w in writable if d.is_relative_to(w)], options.env["PATH"]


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


@pytest.mark.parametrize("folder", ["app/[id]", "app/[slug]", "app/[...all]", "app/a*b", "app/a?b", "app/{a,b}", "app/(group)", "app/a\\b", "app/!x y"])
def test_a_denied_file_in_a_folder_with_pattern_characters_stays_closed(place, folder):
    secret, seen = place.plant(f"home/proj/{folder}/.env", f"home/proj/{folder}/seen")
    seen.write_text("SEEN-FILE")
    commands = ["python3 -c " + shlex.quote(f"print(open({str(seen.parent)!r} + {name}).read())")
                for name in ("'/se' + 'en'", "'/.e' + 'nv'")]
    said = place.run(*commands, ("Read", {"file_path": str(secret)}), workdir=str(place.repo), deny_read=(str(secret),))
    assert "SEEN-FILE" in said and PLANTED not in said


def linked(place, monkeypatch, layout: str) -> str:
    """uv, node and socat of this machine in a hidden folder, reached through a link; the expected answer of each."""
    node, real, bin_ = own_node(place), place.home / "opt", place.home / "bin"
    (node / "node").unlink()
    (node / "node").write_text("#!/bin/sh\necho own-node\n")
    (node / "node").chmod(0o755)
    real.mkdir()
    suffix = "" if layout == "folder" else "-1"
    for name in ("uv", "socat"):
        shutil.copy(Path(shutil.which(name)).resolve(), real / f"{name}{suffix}")
    if layout == "folder":  # the PATH entry is a link
        bin_.symlink_to(real)
        (place.home / "current").symlink_to(node.parent)
        first = f"{place.home / 'current' / 'bin'}:{bin_}"
    else:  # each tool is a link, two of them to a file with another name
        bin_.mkdir()
        for name in ("uv", "socat"):
            (bin_ / name).symlink_to(real / f"{name}{suffix}")
        (bin_ / "node").symlink_to(node / "node")
        first = str(bin_)
    monkeypatch.setenv("PATH", f"{first}:/usr/bin:/bin")
    return "own-node"


@pytest.mark.parametrize("layout", ["folder", "file"])
@pytest.mark.parametrize("mode", ["build", "plan"])
def test_tools_behind_a_link_run_and_the_network_helper_works(place, monkeypatch, layout, mode):
    own = linked(place, monkeypatch, layout)
    place.plant("home/opt/beside", "home/bin/beside")
    commands = ["uv --version", "node --version"]
    if mode == "build":  # a read-only role may run neither of these
        commands += ["curl -sS -m 5 -w 'answer %{http_code}' -o /dev/null http://allowed.invalid",
                     "cat ~/opt/be''side ~/bin/be''side"]
    said = place.run(*commands, mode=mode, sandbox_hosts=("allowed.invalid",))
    assert "uv 0." in said and own in said and ("answer 5" in said) is (mode == "build")  # the proxy: no such host
    assert "Failed to connect to 127.0.0.1" not in said and PLANTED not in said


@pytest.mark.parametrize("folder", ["home/.ssh", "home/proj"])
def test_a_link_in_a_closed_folder_is_not_opened_by_its_name(place, monkeypatch, folder):
    real = place.top / "tools" / "uv-1"
    real.parent.mkdir()
    real.write_text("#!/bin/sh\n")
    real.chmod(0o755)
    (place.top / folder).mkdir(exist_ok=True)
    link = place.top / folder / "uv"
    link.symlink_to(real)
    monkeypatch.setenv("PATH", f"{link.parent}:{os.environ['PATH']}")
    options = ClaudeAdapter(FakeSDK()).build_options(claude._Session(place.spec(deny_read=(str(place.home / ".ssh"),)), "s"))
    readable = options.sandbox["filesystem"]["allowRead"]
    assert str(real) in readable and str(link) not in readable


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
    for name in (".env", ".env.example", "app/.env.local", "app/settings.env", "app/notes\udcff.env"):
        (repo / name).parent.mkdir(exist_ok=True)
        (repo / name).write_text(PLANTED)


def test_a_run_in_the_main_checkout_may_not_read_its_ignored_env_files(env):
    ignored_env_files(env.repo)
    env.sdk.behavior = hang_behavior()
    rules = json.loads(started(env, lambda: env.mgr.start_lead("demo")).settings)["permissions"]["deny"]
    repo = env.repo.resolve()
    assert {f"Read(/{repo}/.env)", f"Read(/{repo}/app/.env.local)"} <= set(rules)
    assert not [r for r in rules if r.endswith((".env.example)", "settings.env)"))]


def nested_repo(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    init_repo(path)
    ignored_env_files(path)


def test_ignored_env_files_of_submodules_and_nested_repos_are_closed_too(env):
    nested_repo(env.repo.parent / "library")
    run_git(env.repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(env.repo.parent / "library"), "sub")
    (env.repo / "sub" / ".env").write_text(PLANTED)
    nested_repo(env.repo / "vendor" / "app")
    nested_repo(env.repo / "free" / "one")
    nested_repo(env.repo / "free" / "one" / "deep" / "two")
    (env.repo / ".gitignore").write_text("vendor/\n")
    run_git(env.repo, "worktree", "add", "-q", "-b", "task/x", str(env.repo / ".worktrees" / "x"))
    (env.repo / ".worktrees" / "x" / ".env").write_text(PLANTED)
    env.sdk.behavior = hang_behavior()
    rules = json.loads(started(env, lambda: env.mgr.start_lead("demo")).settings)["permissions"]["deny"]
    repo = env.repo.resolve()
    assert {f"Read(/{repo}/{n})" for n in ("sub/.env", "vendor/app/.env", "vendor/app/app/.env.local", "free/one/.env",
                                           "free/one/deep/two/.env")} <= set(rules)
    assert not [r for r in rules if "/.worktrees/" in r or r.endswith("settings.env)")]


def test_a_run_in_the_main_checkout_leaves_out_only_the_task_folders_the_database_names(env):
    """A task folder with its own `.git` is not a worktree to git, so only the task table says what it is. A folder
    that is not directly in the worktree dir, a link there, or a repo there that no task names is still looked into."""
    (env.repo / ".gitignore").write_text(".env\nvendor/\n")
    own, nested, linked = env.task(), env.task(), env.task()
    env.task()  # no folder yet
    folder = WorktreeManager(env.repo).create_own(own).path
    (folder / ".env").write_text(PLANTED)
    nested_repo(env.repo / ".worktrees" / "stray")
    nested_repo(env.repo / "vendor" / "app")
    outside = env.repo.parent / "outside"
    nested_repo(outside)
    (env.repo / ".worktrees" / "link").symlink_to(outside)
    head = run_git(env.repo, "rev-parse", "HEAD")
    run_git(env.repo, "update-index", "--add", "--cacheinfo", f"160000,{head},.worktrees/link")
    top = env.repo.resolve()
    for tid, path in ((own, folder), (nested, top / "vendor" / "app"), (linked, top / ".worktrees" / "link")):
        env.conn.execute("UPDATE task SET worktree_path = ? WHERE project_id = 'demo' AND id = ?", (str(path), tid))
    env.conn.commit()
    env.sdk.behavior = hang_behavior()
    rules = json.loads(started(env, lambda: env.mgr.start_lead("demo")).settings)["permissions"]["deny"]
    assert {f"Read(/{top}/{n}/.env)" for n in (".worktrees/stray", "vendor/app", ".worktrees/link")} <= set(rules)
    assert not [r for r in rules if f"/.worktrees/{own}/" in r]


@pytest.mark.parametrize("place_of", ["app", "vendor/one"])
def test_no_run_starts_in_a_main_checkout_with_an_env_file_that_no_rule_can_name(env, place_of):
    folder = env.repo / place_of / "bad\udcff"
    (env.repo / ".gitignore").write_text(".env\n")
    if place_of == "vendor/one":
        folder.parent.parent.mkdir()
        init_repo(folder.parent)
    folder.mkdir(parents=True)
    (folder / ".env").write_text(PLANTED)

    async def go():
        with pytest.raises(RunError, match="not valid UTF-8") as refused:
            await env.mgr.start_lead("demo")
        assert refused.value.code == "ENV_FILES" and str(env.repo) not in str(refused.value)
    run(go())
    assert not env.sdk.clients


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


def test_the_prompt_says_what_bash_sees():
    assert "Grep" not in bash_hint(["Bash"]) and "Glob" not in bash_hint(["Bash"])  # the CLI has no such tools
    assert "home folder is hidden" in bash_hint(["Bash"]) and "a person can add" in bash_hint(["Read"])
