import os
import subprocess
from pathlib import Path

import pytest

from moshpit import db

# Git isolation for the whole session: fake global identity, no system config, scratch cwd, and a guard on the
# real repo's .git/config. See tests/git_isolation.py.
pytest_plugins = ["tests.git_isolation"]


def run_git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


@pytest.fixture(autouse=True)
def _no_user_config(tmp_path, monkeypatch):
    """Tests never read the real ~/.moshpit/config.yaml."""
    monkeypatch.setenv("MOSHPIT_CONFIG", str(tmp_path / "no-user-config" / "config.yaml"))


@pytest.fixture
def real_home(monkeypatch):
    """The git isolation points HOME at a scratch dir. A test that runs the real sandbox needs the real one: the runner
    binds the uv python builds under it (a venv's python links into them). Such a test runs no git."""
    import pwd
    monkeypatch.setenv("HOME", pwd.getpwuid(os.getuid()).pw_dir)


TEST_BASE = "http://127.0.0.1:8765"


@pytest.fixture(autouse=True)
def _logged_in_test_client(monkeypatch):
    """Every TestClient of an app logs in the way a person does: the one-time login URL sets the session cookie, and
    writes carry the app's own Origin. The auth is the real one; `TestClient(app, anonymous=True)` skips the login
    (the tests of the auth itself use it)."""
    from fastapi.testclient import TestClient

    init = TestClient.__init__

    def logged_in(self, app, *args, anonymous=False, **kwargs):
        kwargs.setdefault("base_url", TEST_BASE)
        init(self, app, *args, **kwargs)
        session = getattr(getattr(app, "state", None), "session", None)
        if anonymous or session is None:
            return
        url = session.new_login_url(TEST_BASE)
        r = self.get(url.removeprefix(TEST_BASE), follow_redirects=False)
        assert r.status_code == 303, r.text
        self.headers["Origin"] = TEST_BASE

    monkeypatch.setattr(TestClient, "__init__", logged_in)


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
    """usage_by_role logs a project.yaml load problem once per process; every test starts with an empty record."""
    from moshpit.runs import routes

    routes._load_warned.clear()
    yield
    routes._load_warned.clear()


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
    return init_repo(tmp_path / "repo")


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
def conn(tmp_path):
    path = tmp_path / "m.db"
    db.init_db(path)
    c = db.connect(path)
    yield c
    c.close()


class _NoLiveSDK:
    """Stands in for ClaudeSDKClient in tests: a real session costs money and needs a seat."""

    def __init__(self, *a, **kw):
        raise RuntimeError("real Claude SDK session in a test; use a fake adapter or set MOSHPIT_LIVE=1")


@pytest.fixture(autouse=True)
def _sandbox_tools(monkeypatch):
    """Tests do not depend on bubblewrap and socat being installed; test_claude_adapter checks the missing case."""
    if os.environ.get("MOSHPIT_LIVE") != "1":
        from moshpit.workers import claude
        monkeypatch.setattr(claude, "sandbox_missing", lambda: [])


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
