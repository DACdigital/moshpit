"""The design setups that a test follows with its own git writes return only when the design commit has ended. git
moves HEAD before it releases the index lock, so a commit in the log can still be running. A hook holds it there."""

import pytest

from tests.conftest import init_repo
from tests.flow_env import make_api
from tests.test_design_gate import flow  # noqa: F401 (flow is a fixture)
from tests.test_flow import _design_gate

pytestmark = pytest.mark.usefixtures("repo_hooks_run")


@pytest.fixture
def repo(tmp_path):
    path = init_repo(tmp_path.parent / f"{tmp_path.name}-repo")
    hook = path / ".git" / "hooks" / "reference-transaction"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text('#!/bin/sh\n[ "$1" = committed ] && [ -e .git/index.lock ] || exit 0\n'
                    'case "$(git log -1 --format=%s)" in "Design v1"*) sleep 2;; esac\n')
    hook.chmod(0o755)
    return path


def test_the_design_gate_tests_start_after_the_design_commit(flow):
    flow.git("add", "--", ".moshpit/design")


def test_the_design_decide_tests_start_after_the_design_commit(tmp_path, repo, monkeypatch):
    client, f = make_api(tmp_path, repo, monkeypatch)
    with client:
        f.ok(client.post("/v1/projects", json={"name": "Demo", "repo_path": str(repo)}), 201)
        f.sign_discovery()
        _design_gate(f)
        f.git("add", "--", ".moshpit/design")
