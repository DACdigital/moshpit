"""Every text moshpit gives an agent says to merge main into the task branch, not to rebase it."""

import asyncio
from functools import partial
from unittest.mock import AsyncMock, MagicMock

import pytest

from moshpit.flow import buildstart
from moshpit.flow.builder_prompt import builder_prompt
from moshpit.flow.service import FlowService, merge_check_message
from moshpit.gates.errors import GateError
from moshpit.template import write_template
from moshpit.workers.claude import remote_git_deny
from tests.run_env import Env

def says_merge(text: str, main: str = "main") -> None:
    assert f"merge {main} into your branch, do not rebase" in text.lower()
    assert "git rebase" not in text and "origin/" not in text


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    yield e
    e.close()


def test_the_template_rule(repo):
    write_template(repo, "Demo", main_branch="trunk")
    says_merge((repo / ".moshpit" / "rules" / "process.md").read_text(), "trunk")


def test_the_builder_prompt_names_the_projects_main_branch(env):
    tid = env.task(status="building")
    env.conn.execute("UPDATE project SET main_branch = 'trunk'")
    task = dict(env.conn.execute("SELECT * FROM task WHERE id = ?", (tid,)).fetchone())
    text = builder_prompt(env.conn, task)
    says_merge(text, "trunk")
    assert "git merge trunk" in text


@pytest.mark.parametrize("reason", ["conflict", "tests_fail", "acceptance_fail"])
def test_a_send_back_after_a_merge_check(reason):
    says_merge(merge_check_message({"reason": reason, "item": "R-1"}, "main"))


def test_the_refusal_of_a_fetch():
    says_merge(remote_git_deny("trunk"), "trunk")
    assert "`git merge trunk`" in remote_git_deny("trunk")


def test_a_first_build_is_told_the_command_over_an_older_rule(env):
    tid = env.task(status="ready")
    env.conn.execute("UPDATE project SET main_branch = 'trunk'")
    task = dict(env.conn.execute("SELECT * FROM task WHERE id = ?", (tid,)).fetchone())
    text = builder_prompt(env.conn, task)
    says_merge(text, "trunk")
    assert "`git merge trunk`" in text and "holds over an older rule" in text


@pytest.mark.parametrize("code", ["MERGE_CHECK", "MERGE_HYGIENE"])
def test_a_merge_request_that_failed_sends_the_task_back_with_no_order_to_rebase(code):
    message = merge_check_message({"reason": "conflict"}, "trunk")
    flow = MagicMock()
    flow.conn.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = None
    flow._open_merge_gate.return_value = None
    flow.request_merge.side_effect = GateError(409, code, message)
    flow._send_back = AsyncMock()
    flow._wait_for_keys = AsyncMock()
    flow._merge_refused = partial(FlowService._merge_refused, flow)

    asyncio.run(FlowService._auto_merge_request(flow, "demo", "T-1"))

    text = flow._send_back.call_args.args[2]
    assert message in text and "rebase" not in text.replace(message, "").lower()
    says_merge(text, "trunk")


def test_the_hint_for_a_missing_file_names_the_projects_main_branch():
    assert buildstart.merge_first("trunk") == "merge trunk into the task branch"
