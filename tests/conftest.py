import asyncio
import inspect
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from moshpit import db
from tests.waiting import WAIT_S
from tools import tmpfolder

# Git isolation for the whole session: fake global identity, no system config, scratch cwd, and a guard on the
# real repo's .git/config. See tests/git_isolation.py.
pytest_plugins = ["tests.git_isolation"]

try:
    from playwright.sync_api import expect
except ImportError:  # the UI tests then skip
    pass
else:  # Playwright's own limit is 5 s, which a loaded machine exceeds: expect() waits like the other waits
    expect.set_options(timeout=WAIT_S * 1000)

VERSION_TIMEOUT = 5  # seconds for one `--version` call
VERSION_TOOLS = (
    ("git", ("git",)),
    ("bwrap", ("bwrap",)),
    ("chrome", ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")),
)


def _version_of(names):
    """First line of `<tool> --version` for the first tool found, or "not found". Never raises."""
    for name in names:
        exe = shutil.which(name)
        if exe is None:
            continue
        try:
            out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=VERSION_TIMEOUT,
                                 check=False, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            continue
        lines = out.stdout.strip().splitlines()
        if out.returncode == 0 and lines:
            return lines[0].strip()
    return "not found"


def pytest_report_header(config):
    """Name the tool versions in the first lines of every run, so a version difference shows in the first red run."""
    return [f"{label}: {_version_of(names)}" for label, names in VERSION_TOOLS]


def run_git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


FAILED = pytest.StashKey[bool]()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    if report.failed:
        item.stash[FAILED] = True
    return report


@pytest.fixture(autouse=True, scope="session")
def _client_on_loopback():
    """moshpit answers only on localhost or an IP address, so a TestClient that names no base_url uses loopback in
    place of its own "testserver". A websocket test gives a full ws:// URL: the client ignores base_url there.
    A base_url with "localhost" arrives on 127.0.0.1, as over a real socket: its address is never a name."""
    from fastapi.testclient import TestClient

    real = TestClient.__init__

    def init(self, app, base_url="http://127.0.0.1", *args, **kwargs):
        real(self, app, base_url, *args, **kwargs)
        inner = self._transport.app

        async def connected(scope, receive, send):
            if (scope.get("server") or [""])[0] == "localhost":
                scope["server"] = ("127.0.0.1", scope["server"][1])
            await inner(scope, receive, send)

        self._transport.app = connected

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(TestClient, "__init__", init)
        yield


@pytest.fixture(autouse=True, scope="session")  # session: also sees a server that a module fixture starts
def one_event_loop():
    """While a TestClient is open (`with client:`) or a uvicorn server serves in a thread, the app lives on that loop. A
    test that runs a second loop leaves the app's background work on a loop that closes, and the server stop then fails
    at random. Such a call fails here."""
    import anyio
    import uvicorn
    from fastapi.testclient import TestClient
    runners = (asyncio.runners.__file__, str(Path(anyio.__file__).parent))  # asyncio.run and anyio.run
    enter, leave, serve, apps = TestClient.__enter__, TestClient.__exit__, uvicorn.Server.serve, []

    async def serving(self, sockets=None):
        apps.append(self)
        try:
            await serve(self, sockets)
        finally:
            apps.remove(self)

    def guarded(real, through=()):  # `through`: what may stand between the caller and `real`
        def run(self, main, **kw):
            frame = sys._getframe(1)
            while frame.f_code.co_filename.startswith(through):
                frame = frame.f_back
            if apps and Path(frame.f_code.co_filename).is_relative_to(Path(__file__).parent):
                if inspect.iscoroutine(main):
                    main.close()
                raise AssertionError(
                    f"{frame.f_code.co_filename}:{frame.f_lineno} runs a second event loop while an app runs. Run it on "
                    "the app's loop: client.portal.call(func, *args), or for a server in a thread "
                    "asyncio.run_coroutine_threadsafe(coro, its_loop).result()")
            return real(self, main, **kw)
        return run

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(TestClient, "__enter__", lambda self: (enter(self), apps.append(self))[0])
        patch.setattr(TestClient, "__exit__", lambda self, *a: (apps.remove(self), leave(self, *a))[1])
        patch.setattr(uvicorn.Server, "serve", serving)
        patch.setattr(asyncio.Runner, "run", guarded(asyncio.Runner.run, runners))
        loop = asyncio.BaseEventLoop
        patch.setattr(loop, "run_until_complete", guarded(loop.run_until_complete))
        yield


@pytest.fixture(autouse=True)
def _no_folders_beside_tmp_path(request, tmp_path):
    """pytest deletes the tmp_path of a passed test, but not the folders tests make beside it (`<tmp_path>-repo`)."""
    yield
    if not request.node.stash.get(FAILED, False):
        for path in tmp_path.parent.glob(f"{tmp_path.name}-*"):
            tmpfolder.remove_tree(path)


@pytest.fixture(autouse=True, scope="session")
def _no_real_temp_roots(tmp_path_factory):
    """A test that runs test.sh or a tool never creates or deletes folders in the real /dev/shm or /tmp."""
    with pytest.MonkeyPatch.context() as patch:
        for name in ("TEST_TMP_SHM_ROOT", "TEST_TMP_DISK_ROOT"):
            patch.setenv(name, str(tmp_path_factory.mktemp(name.lower())))
        yield


@pytest.fixture(autouse=True)
def _no_user_config(tmp_path, monkeypatch):
    """Tests never read the real ~/.moshpit/config.yaml. Projects may live anywhere under the test temp dir."""
    cfg = tmp_path.parent / f"{tmp_path.name}-user-config" / "config.yaml"  # beside tmp_path: some tests make it a git repo
    cfg.parent.mkdir(exist_ok=True)
    cfg.write_text(f"fs:\n  roots: ['{tmp_path.parent}']\n")
    monkeypatch.setenv("MOSHPIT_CONFIG", str(cfg))


def bind_rw(monkeypatch, path):
    """Let a sandboxed project command write into `path`: the sandbox's /tmp is private, so a file a fake tool writes
    there would be invisible to the test."""
    from moshpit import sandbox
    real = sandbox.run_project_command
    monkeypatch.setattr(sandbox, "run_project_command",
                        lambda *a, **k: real(*a, **{**k, "rw": [*k.get("rw", []), path]}))


@pytest.fixture
def real_home(monkeypatch):
    """The git isolation points HOME at a scratch dir. A test that runs the real sandbox needs the real one: the runner
    binds the uv python builds under it (a venv's python links into them). Such a test runs no git. The HOME the
    session started with, not the passwd entry: in a CI container root's passwd home is /root, while HOME (and uv's
    pythons) are elsewhere."""
    import pwd

    from tests import git_isolation
    monkeypatch.setenv("HOME", git_isolation._state.get("saved", {}).get("HOME") or pwd.getpwuid(os.getuid()).pw_dir)


@pytest.fixture
def real_toolchain(monkeypatch):
    """A test that runs a python driver in the real sandbox (the render) and also runs git: HOME stays the scratch
    one (git isolation), and the runner binds the uv python builds and browsers from the real HOME (a venv's python
    links into them)."""
    import pwd

    from moshpit import sandbox
    from tests import git_isolation
    home = Path(git_isolation._state.get("saved", {}).get("HOME") or pwd.getpwuid(os.getuid()).pw_dir)
    monkeypatch.setattr(sandbox, "toolchain_ro", lambda: [home / ".local/share/uv/python", home / ".cache/ms-playwright"])


@pytest.fixture(autouse=True)
def _own_data_dir(tmp_path, monkeypatch):
    """Tests never write the real ~/.moshpit: the data dir (staged CLI wrapper, gh tmp dir) is inside tmp, and no
    wrapper copy of an earlier test is carried over."""
    from moshpit import neutral
    from moshpit.workers import claude

    monkeypatch.setenv("MOSHPIT_DB", str(tmp_path / "data" / "moshpit.db"))
    monkeypatch.setattr(claude, "_staged", None, raising=False)
    monkeypatch.setattr(neutral, "_data_dir", None)


@pytest.fixture(autouse=True)
def _own_sandbox_registry(monkeypatch):
    """What a test registers with sandbox.protect goes with it. The lists grow with every app, and each sandboxed command
    reads them all: late in a long run a command took seconds and a test ran out of its wait. What a module or session
    fixture registered is there already, and stays."""
    from moshpit import sandbox

    monkeypatch.setattr(sandbox, "_protected", list(sandbox._protected))
    monkeypatch.setattr(sandbox, "_seat_dbs", list(sandbox._seat_dbs))


@pytest.fixture(autouse=True)
def _disk_guard_off(monkeypatch):
    """The disk guard reads the real host disk: a test that does not check the guard must not depend on how full it is."""
    monkeypatch.setenv("MOSHPIT_MIN_FREE_GB", "0")


@pytest.fixture(autouse=True)
def _no_machine_forge_token(monkeypatch):
    """CI sets GH_TOKEN for the pytest step and a developer may have GITHUB_TOKEN. The start environment is read from
    /proc/self/environ, which delenv does not change, so the names of the forge tokens are dropped from what
    `startup.start_env_names` returns. A test that names its own start env sets it after this and wins."""
    from moshpit import startup

    real = startup.start_env_names
    monkeypatch.setattr(startup, "start_env_names", lambda: real() - set(startup.GITHUB_TOKEN_NAMES))


@pytest.fixture
def short_stop_grace(monkeypatch):
    """For tests where a stop waits out a turn that ignores the interrupt and the length of that wait is not under
    test: the same interrupt, then cancel, after a fraction of a second."""
    from moshpit.workers import claude

    monkeypatch.setattr(claude, "STOP_GRACE_S", 0.2)


@pytest.fixture(autouse=True)
def _forge_scope(tmp_path):
    """Hosts built by tests.forge_helpers use a data dir inside tmp."""
    from tests import forge_helpers

    forge_helpers.SCOPE["data_dir"] = tmp_path / "forge-scope"


@pytest.fixture(autouse=True)
def _no_real_cli(monkeypatch):
    """Tests never look for the real claude CLI: the adapter gets a fixed absolute path (a test that runs a fake CLI
    sets its own). That path is no program, so its version is answered here; every other one is really asked."""
    from moshpit.workers import claude

    monkeypatch.setattr(claude, "resolve_cli", lambda: "/FAKE/claude")
    real = claude.cli_version_line

    async def version_line(cli_path, env, timeout, args=("--version",)):
        if env["MOSHPIT_CHILD_CLI"] != "/FAKE/claude":
            return await real(cli_path, env, timeout, args)
        if args == ("--version",):
            return ".".join(map(str, claude.MIN_CLI)).encode()
        return b'{"loggedIn": true, "authMethod": "api_key", "apiKeySource": "ANTHROPIC_API_KEY"}'  # `auth status`

    monkeypatch.setattr(claude, "cli_version_line", version_line)


@pytest.fixture(autouse=True)
def _allow_local_path_remotes(monkeypatch):
    """Production allows only ssh remotes; tests push to local bare repos, so they also allow `file`."""
    from moshpit.integrations import push

    monkeypatch.setattr(push, "EXTRA_PROTOCOLS", ("file",), raising=False)


@pytest.fixture(autouse=True)
def _mirror_exists(monkeypatch):
    """No moshpit mirror exists yet, so production refuses every push. Tests of the push checks and of the merge flow
    stand in for a later mirror: the push source is the test repo. tests/test_push_gate.py overrides this fixture."""
    from moshpit.integrations import push

    monkeypatch.setattr(push, "mirror_source", lambda project: Path(project["repo_path"]), raising=False)


@pytest.fixture(autouse=True)
def _fresh_load_warning_dedup():
    """usage_by_role logs a project.yaml load problem once per process, and neutral_actor logs a personal actor once;
    every test starts with both records empty, so a warning depends only on the test itself."""
    from moshpit import privacy
    from moshpit.runs import routes

    routes._load_warned.clear()
    privacy._warned.clear()
    yield
    routes._load_warned.clear()
    privacy._warned.clear()


def fake_push_files(folder, data_dir, pid):
    """What a push needs before it may reach the network: a fake deploy key in `folder`, and in the data dir the folder
    of the mirrors (for the push lock) and the project's confirmed host key file. Returns the key path."""
    key = folder / "fake_deploy"
    key.write_text("FAKE")
    key.chmod(0o600)
    (data_dir / "mirrors").mkdir(mode=0o700, exist_ok=True)
    hosts = data_dir / "known_hosts"
    hosts.mkdir(mode=0o700, exist_ok=True)
    (hosts / pid).write_text("fake.invalid ssh-ed25519 FAKE\n")
    (hosts / pid).chmod(0o600)
    return str(key)


@pytest.fixture
def repo_hooks_run():
    """For a test that uses a repo hook to make a real git step fail: moshpit's git calls run no hook, so this one
    option is replaced (by a repeat of another) in this test only."""
    from moshpit import privacy
    at = privacy.NO_PROGRAMS.index("core.hooksPath=/dev/null")
    privacy.NO_PROGRAMS[at] = "gc.auto=0"
    yield
    privacy.NO_PROGRAMS[at] = "core.hooksPath=/dev/null"


def init_repo(path):
    """A git repo on branch main with one commit."""
    path.mkdir()
    run_git(path, "init", "-q", "-b", "main")
    (path / "README.md").write_text("hello\n")
    run_git(path, "add", ".")
    run_git(path, "commit", "-q", "-m", "init")
    return path


@pytest.fixture
def repo(tmp_path):
    """A temp git repo on branch main with one commit."""
    return init_repo(tmp_path.parent / f"{tmp_path.name}-repo")


@pytest.fixture(scope="session")
def flow_templates(tmp_path_factory):
    """Project-at-Build states, each built once per session. See tests/flow_env.py."""
    from tests.flow_env import FlowTemplates

    templates = FlowTemplates(tmp_path_factory.mktemp("flow-templates"))
    yield templates
    templates.release()


@pytest.fixture
def build_api(tmp_path, repo, monkeypatch, flow_templates):
    """`build_api(**make_api_kwargs)` returns (client, flow) with the project already at Build: a private copy of
    the shared template. Use `with client:` like after make_api. The template is built with the same project
    settings and the same auto_review, dispatch_auto and advisor_auto as the call (make_api defaults when not
    passed), so a copy is never built for other options than the test asks for."""
    from tests.flow_env import make_build_api

    return lambda **kw: make_build_api(flow_templates, tmp_path, repo, monkeypatch, **kw)


@pytest.fixture
def data_dir(conn):
    """The moshpit data dir: the folder of the test database. Config and token files go here, never into tmp_path."""
    from moshpit.integrations.config import data_dir_of

    d = data_dir_of(conn)
    assert d is not None
    return d


@pytest.fixture
def conn(tmp_path):
    path = tmp_path / "db" / "m.db"
    db.init_db(path)
    c = db.connect(path)
    yield c
    c.close()


class _NoLiveSDK:
    """Stands in for ClaudeSDKClient in tests: a real session costs money and needs a seat."""

    def __init__(self, *a, **kw):
        raise RuntimeError("real Claude SDK session in a test; use a fake adapter or set MOSHPIT_LIVE=1")


class _AgentSandboxView:
    """The sandbox module as agent runs see it on a host without bwrap: the probe passes, unless a test replaced
    sandbox.available itself (test_sandbox_refusals checks the failing probe). The runner keeps the real probe."""

    def __init__(self, module):
        self._module, self._real = module, module.available

    def __getattr__(self, name):
        return getattr(self._module, name)

    def available(self):
        return (True, "") if self._module.available is self._real else self._module.available()


@pytest.fixture(autouse=True)
def _sandbox_tools(monkeypatch):
    """Tests do not depend on bubblewrap and socat being installed; test_claude_adapter checks the missing case."""
    if os.environ.get("MOSHPIT_LIVE") != "1":
        from moshpit import sandbox
        from moshpit.workers import claude
        monkeypatch.setattr(claude, "sandbox_missing", lambda: [])
        monkeypatch.setattr(sandbox, "nested_available", lambda: (True, ""))  # test_sandbox_start checks the real one
        if not shutil.which("bwrap"):
            monkeypatch.setattr(claude, "project_sandbox", _AgentSandboxView(sandbox))


@pytest.fixture(autouse=True)
def _no_live_sdk(monkeypatch):
    import os

    if os.environ.get("MOSHPIT_LIVE") == "1":
        return
    from moshpit.workers import claude

    real_init = claude.ClaudeAdapter.__init__

    def guarded(self, client_factory=None, *a, **kw):
        if client_factory is None or client_factory is claude.ClaudeSDKClient:
            client_factory = _NoLiveSDK
        real_init(self, client_factory, *a, **kw)

    monkeypatch.setattr(claude.ClaudeAdapter, "__init__", guarded)


@pytest.fixture
def user_config(tmp_path, monkeypatch) -> Path:
    """A user config of this test's own, for a test that sets one: the session's is shared with every later test.
    moshpit's git finds it through HOME, the test's git through GIT_CONFIG_GLOBAL."""
    home = tmp_path / "user-home"
    home.mkdir()
    path = home / ".gitconfig"
    shutil.copy(os.environ["GIT_CONFIG_GLOBAL"], path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(path))
    return path


@pytest.fixture
def task_evidence_default():
    """Ask for this to run with moshpit's own default of `task_evidence` (on)."""


@pytest.fixture(autouse=True)
def _task_evidence_off(request, monkeypatch):
    """Most tests call moshpit_done without evidence: here a project is asked only when project.yaml says true."""
    if "task_evidence_default" in request.fixturenames:
        return
    from moshpit.flow import hygiene
    monkeypatch.setattr(hygiene, "task_evidence_on", lambda p: hygiene._project_yaml(p, "task_evidence") is True)
