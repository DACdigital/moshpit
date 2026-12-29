"""At the start of a task run moshpit adds the merge of the project's main branch to what a role that may commit can
run. The role files stay as they are."""

import asyncio
import json
import re
from pathlib import Path

import pytest

from moshpit import agent_view
from moshpit.flow.builder_prompt import builder_prompt, merge_main, update_hint
from moshpit.flow.service import merge_check_message
from moshpit.runs.manager import bash_hint
from moshpit.runs.merge_commands import added, merge_commands
from moshpit.template import write_template
from moshpit.workers.claude import remote_git_deny, tool_allowed, without_merge_commands
from moshpit.workers.readonly import read_only_bash
from moshpit.worktree import WorktreeManager
from tests.run_env import Env
from tests.test_runs import finish_behavior

COMMIT = "Bash(git commit*)"


def lines(main: str) -> list[str]:
    return [f"Bash(git merge {main})", "Bash(git merge --continue)", "Bash(git merge --abort)"]


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    yield e
    e.close()


def rule(env, mode: str, pattern: str | None, role: str | None = None) -> None:
    env.conn.execute("INSERT INTO gate_rule (project_id, uid, gate, role_id, action_pattern, mode, level, created_at)"
                     " VALUES ('demo', hex(randomblob(8)), 'risky', ?, ?, ?, 2, '2026-01-01T00:00:00Z')",
                     (role, pattern, mode))
    env.conn.commit()


def get(env, role="backend-dev", mode="build", allow=(COMMIT,), deny=(), main="main") -> list[str]:
    return added(env.conn, "demo", role, mode, {"allow": list(allow), "deny": list(deny)}, main)


@pytest.mark.parametrize("main", ["main", "release/2"])
def test_a_builder_that_may_commit_gets_the_three_commands_and_nothing_wider(env, main):
    got = get(env, main=main)

    assert got == lines(main) and not any("*" in line for line in got)
    for command in merge_commands(main):
        assert tool_allowed(got, "Bash", {"command": command}), command
    for command in ("git merge feature", f"git merge {main}-x", f"git merge {main} -X theirs",
                    f"git merge --no-verify {main}", "git merge --continue --no-verify", "git merge --abort x",
                    f"git merge {main} && touch x", f"git rebase {main}", f"git rebase --exec ls {main}"):
        assert not tool_allowed(got, "Bash", {"command": command}), command


@pytest.mark.parametrize("main", ["ma*n", "-x", "a b", "x)", "a;b", "task/x", "HEAD", ""])
def test_a_name_that_is_not_a_plain_branch_name_adds_nothing(env, main):
    assert get(env, main=main) == []


@pytest.mark.parametrize("over", [
    {"allow": ["Read", "Bash(git add*)"]}, {"allow": []}, {"mode": "plan"}, {"role": "lead"}, {"role": "planner"},
    {"role": "reviewer"}], ids=str)
def test_only_a_build_role_that_may_commit_gets_them(env, over):
    assert get(env, **over) == []


@pytest.mark.parametrize("deny", ["Bash", "Bash(git*)", "Bash(git merge*)", "Bash(git merge:*)"])
def test_a_deny_of_the_role_wins(env, deny):
    assert get(env, deny=[deny]) == []
    assert get(env, deny=["Bash(git merge --abort)"]) == lines("main")[:2]


@pytest.mark.parametrize("mode", ["deny", "human", "lead"])
def test_a_gate_rule_on_a_command_wins(env, mode):
    rule(env, mode, "Bash(git merge --*)", role="frontend-dev")
    assert get(env) == lines("main")  # a rule of another role
    rule(env, mode, "Bash(git merge --*)")
    assert get(env) == lines("main")[:1]
    rule(env, mode, "Bash(git merge*)", role="backend-dev")
    assert get(env) == []


@pytest.mark.parametrize("pattern", ["Bash(git*)", "Bash(*)", "Bash"])
@pytest.mark.parametrize("mode", ["deny", "human", "lead"])
def test_a_wide_gate_rule_wins(env, mode, pattern):
    rule(env, mode, pattern)
    assert get(env) == []


def test_only_a_rule_of_risky_calls_with_a_pattern_that_is_not_auto_counts(env):
    for mode in ("human", "deny"):
        rule(env, mode, None)
        rule(env, mode, None, role="backend-dev")
    rule(env, "auto", "Bash(git merge*)")
    env.conn.execute("INSERT INTO gate_rule (project_id, uid, gate, action_pattern, mode, level, created_at) VALUES"
                     " ('demo', 'x', 'dependency', 'Bash(git*)', 'deny', 2, '2026-01-01T00:00:00Z')")
    assert get(env) == lines("main")


def test_the_projects_lead_gets_none_under_any_role_name(env):
    env.conn.execute("UPDATE project SET lead_role = 'backend-dev'")
    assert get(env) == []


@pytest.mark.parametrize("deny", ["Bash(git commit*)", "Bash(git commit:*)", "Bash(git commit *)"])
def test_a_role_that_is_denied_a_commit_gets_none(env, deny):
    assert get(env, deny=[deny]) == []


@pytest.mark.parametrize("allow, may", [("Bash(git commit *)", True), ("Bash(git*)", True), ("Bash", True),
                                        ("Bash(*)", True), ("Bash(git commit:*)", False), ("Bash(git add*)", False)])
def test_may_commit_is_what_the_allow_list_says_about_a_commit_call(env, allow, may):
    assert get(env, allow=[allow]) == (lines("main") if may else [])


def run_of(env, allow: list[str], *, own: bool, prompt: str | None = None) -> object:
    """The spec of one run of A-05, whose role has `allow`."""
    env.conn.execute("UPDATE role SET tools = json_object('allow', json(?))", (json.dumps(allow),))
    env.conn.commit()
    tid = env.task()
    folder = WorktreeManager(env.repo).create(tid).path if own else Path(env.repo)
    env.conn.execute("UPDATE task SET worktree_path = ?, branch = ? WHERE id = ?", (str(folder), f"task/{tid}", tid))
    env.conn.commit()
    env.sdk.behavior = finish_behavior()
    specs, start = [], env.mgr.adapter.start

    async def spy(spec):
        specs.append(spec)
        return await start(spec)

    env.mgr.adapter.start = spy

    async def go():
        await env.mgr.start_run("demo", "A-05", tid, prompt=prompt)
        await env.until(lambda: env.run("A-05.1")["status"] != "running")

    asyncio.run(go())
    return specs[0]


SENT_BACK = "The merge request failed.\n\n" + merge_check_message({"reason": "conflict"}, "main")


@pytest.mark.parametrize("allow", [["Read", "Bash(pytest*)"], ["Read", COMMIT]], ids=["cannot commit", "commits"])
def test_only_the_texts_of_a_role_that_may_commit_name_the_merge_command(env, allow):
    task_start = "Task T-1: a\n\n" + update_hint("main") + "\n\n" + SENT_BACK + "\n\n" + merge_main("main")

    spec = run_of(env, allow, own=True, prompt=task_start)

    texts = [spec.system_append, spec.prompt]
    assert [("git merge" in text) for text in texts] == [COMMIT in allow] * 2
    assert ("git merge" in remote_git_deny("main", COMMIT in allow)) is (COMMIT in allow)
    assert "never fetch or pull" in spec.prompt and "do not rebase" in spec.system_append


# what a finding, a spec or a project's own rule may hold
QUOTES = ("Finding: `for (; i < n; i++)` skips the last item. The docs name the wrong command (`git merge dev`), docs/a.md:3\n"
          "Run it (`git merge dev` in your worktree; never fetch or pull), then `x(; y)`: run `git merge dev`, then "
          "`git merge --continue`.")


def test_a_text_moshpit_did_not_write_comes_out_unchanged(env):
    spec = run_of(env, ["Read"], own=True, prompt=QUOTES)

    assert QUOTES in spec.prompt


@pytest.mark.parametrize("reason", ["conflict", "tests_fail", "acceptance_fail"])
def test_each_of_moshpits_sentences_loses_its_command_and_nothing_else(reason):
    note = merge_check_message({"reason": reason, "item": "R-1"}, "release/2")
    text = "\n\n".join(["start", merge_main("release/2"), update_hint("release/2"), note])

    got = without_merge_commands(text)

    assert "git merge" not in got
    assert got == "start\n\n" + without_merge_commands(note)
    assert note.replace("(`git merge release/2` in your worktree; ", "(").replace("(`git merge release/2`; ", "(") \
        == without_merge_commands(note)


@pytest.mark.parametrize("own", [True, False])
def test_the_commands_are_added_in_a_task_folder_only_and_the_files_stay(env, own):
    files = {p: p.read_bytes() for p in Path(env.repo, ".moshpit").rglob("*") if p.is_file()}

    spec = run_of(env, ["Read", COMMIT], own=own)

    assert spec.allowed_tools == ["Read", COMMIT] + (lines("main") if own else [])
    assert spec.main_branch == "main"
    assert {p: p.read_bytes() for p in Path(env.repo, ".moshpit").rglob("*") if p.is_file()} == files


def test_the_agent_view_says_that_moshpit_adds_them(env):
    project = env.conn.execute("SELECT * FROM project WHERE id = 'demo'").fetchone()
    tools = agent_view.detail(env.conn, None, project, "A-05")["tools"]
    assert tools["added"] == lines("main") and not set(lines("main")) & set(tools["allow"])


def test_the_template_and_the_readme(repo):
    write_template(repo, "Demo", "demo")
    assert not any("git merge" in p.read_text() for p in (repo / ".moshpit" / "roles").glob("*.md"))
    assert "`git merge <main>`" in (Path(__file__).parent.parent / "README.md").read_text()


@pytest.mark.parametrize("main", ["main", "release/2"])
def test_every_git_command_in_a_builders_texts_runs_without_a_gate(env, repo, main):
    env.conn.execute("UPDATE project SET main_branch = ?", (main,))
    tid = env.task(status="building")
    task = dict(env.conn.execute("SELECT * FROM task WHERE id = ?", (tid,)).fetchone())
    new = repo.parent / f"{repo.name}-new"
    new.mkdir()
    Path(new, ".git").mkdir()
    write_template(new, "Demo", "demo", main_branch=main, commit=False)
    texts = [builder_prompt(env.conn, task), remote_git_deny(main), bash_hint([]),
             (new / ".moshpit" / "rules" / "process.md").read_text(),
             *(merge_check_message({"reason": r, "item": "R-1"}, main)
               for r in ("conflict", "tests_fail", "acceptance_fail"))]
    commands = {c for text in texts for c in re.findall(r"`(git [^`]+)`", text)}
    assert f"git merge {main}" in commands
    allow = ["Bash(git add*)", COMMIT, *get(env, main=main)]
    for command in commands:
        assert read_only_bash(command, str(repo)) or tool_allowed(allow, "Bash", {"command": command}), command
