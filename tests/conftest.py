import os
import subprocess

import pytest

from moshpit import db


def run_git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


@pytest.fixture(autouse=True)
def _no_user_config(tmp_path, monkeypatch):
    """MOSH-88: tests never read the real ~/.moshpit/config.yaml."""
    monkeypatch.setenv("MOSHPIT_CONFIG", str(tmp_path / "no-user-config" / "config.yaml"))


@pytest.fixture
def repo(tmp_path):
    """A temp git repo on branch main with one commit."""
    path = tmp_path / "repo"
    path.mkdir()
    run_git(path, "init", "-q", "-b", "main")
    (path / "README.md").write_text("hello\n")
    run_git(path, "add", ".")
    run_git(path, "commit", "-q", "-m", "init")
    return path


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
