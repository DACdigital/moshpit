import asyncio
import json

import pytest

from moshpit.flow.builder_prompt import BACKGROUND, update_hint
from moshpit.runs import manager
from moshpit.runs.manager import HANDOFF_PROMPT, RESUME_PROMPT, RunError
from moshpit.workers.base import AuthStatus, Decision
from tests.fakes import (init_msg, rate_limit_msg, result_msg, text_msg)
from tests.run_env import Env


@pytest.fixture
def env(tmp_path, repo, monkeypatch):
    e = Env(tmp_path, repo, monkeypatch)
    yield e
    e.close()


def tools_of(client):
    return client.options.mcp_servers["moshpit"]["tools"]


def finish_behavior(cost=0.2):
    """A worker that writes one line and calls moshpit_done."""
    async def behavior(client, text):
        yield init_msg()
        yield text_msg("working")
        await tools_of(client).done("all done", ["abc123"])
        yield result_msg(cost=cost)
    return behavior


def hang_behavior():
    """A worker that waits until it is interrupted, then ends the turn with an error."""
    async def behavior(client, text):
        yield init_msg()
        await client._gate.wait()
        yield result_msg(subtype="error_during_execution", is_error=True)
    return behavior


def run(coro):
    return asyncio.run(coro)


# start and finish -----------------------------------------------------------------------------

def test_run_to_done(env):
    env.sdk.behavior = finish_behavior()
    tid = env.task()

    async def go():
        r = await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run(r["id"])["status"] != "running")
        return r

    r = run(go())
    assert r["id"] == "A-05.1"
    row = env.run("A-05.1")
    assert row["status"] == "finished" and row["exit_reason"] == "completed"
    assert row["session_id"] and row["worker_version"] == "claude 2.1.337" and row["mode"] == "build"
    assert env.agent("A-05")["status"] == "done" and env.agent("A-05")["task_id"] == tid
    assert env.q("SELECT status, agent_id FROM task WHERE id=?", tid)[0] == {"status": "review", "agent_id": "A-05"}
    kinds = [e["kind"] for e in env.events("A-05.1")]
    assert kinds[0] == "system" and "assistant" in kinds and "usage" in kinds and "turn_end" in kinds
    u = env.q("SELECT cost_estimate_usd_micro, tokens_in FROM usage_record WHERE run_id='A-05.1'")
    assert u == [{"cost_estimate_usd_micro": 200000, "tokens_in": 10}]
    wt = env.q("SELECT worktree_path FROM task WHERE id=?", tid)[0]["worktree_path"]
    assert env.client().options.cwd == wt and "/.worktrees/" in wt
    assert any(a["action"] == "started run" for a in env.q("SELECT action FROM audit_event"))


def test_events_published_on_bus(env):
    env.sdk.behavior = finish_behavior()
    tid = env.task()

    async def go():
        q = env.bus.subscribe()
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run("A-05.1")["status"] != "running")
        out = []
        while not q.empty():
            out.append(q.get_nowait())
        return out

    evs = run(go())
    assert any(e.get("run_id") == "A-05.1" and e.get("kind") == "turn_end" for e in evs)


def test_agent_cannot_have_two_runs(env):
    env.sdk.behavior = hang_behavior()
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        with pytest.raises(RunError) as e:
            await env.mgr.start_run("demo", "A-05", env.task("other"))
        await env.mgr.stop("demo", "A-05.1")
        return e.value

    assert run(go()).code == "AGENT_BUSY"


def test_unknown_agent_and_task(env):
    async def go():
        with pytest.raises(RunError) as e:
            await env.mgr.start_run("demo", "A-99", "T-1")
        assert e.value.code == "AGENT_NOT_FOUND"
        with pytest.raises(RunError) as e:
            await env.mgr.start_run("demo", "A-05", "T-99")
        assert e.value.code == "TASK_NOT_FOUND"

    run(go())


def test_auth_failure_pauses_agent(env):
    async def bad(seat):
        return AuthStatus(False, None, "not logged in")

    env.mgr.adapter.check = bad
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)

    run(go())
    assert env.run("A-05.1")["status"] == "failed" and env.agent("A-05")["status"] == "paused"
    assert env.run("A-05.1")["task_id"] == tid  # a failed start is time on its task too
    assert env.events("A-05.1", "error")[0]["kind"] == "auth"
    assert not env.sdk.clients


# isolation and setup ----------------------------------------------------------------------------

def test_default_setup_resolves_role_and_isolates(env):
    env.sdk.behavior = finish_behavior()
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run("A-05.1")["status"] != "running")

    run(go())
    o = env.client().options
    assert o.model == "sonnet" and o.permission_mode == "default"
    assert "Bash(pytest*)" in o.allowed_tools and "Bash(git push*)" in o.disallowed_tools
    assert o.strict_mcp_config and o.setting_sources == [] and o.max_turns == 60
    assert set(o.mcp_servers) == {"moshpit"}  # role mcp_servers is empty: nothing else
    assert "backend developer" in o.system_prompt["append"] and "Write the failing test first" in o.system_prompt["append"]
    assert o.mcp_servers["moshpit"]["lead"] is False


def test_runs_may_not_read_moshpit_data_or_other_projects(env, tmp_path, monkeypatch):
    from moshpit.runs.manager import deny_read
    other = tmp_path / "other-repo"
    env.conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES"
                     " ('other', 'u-other', 'Other', ?, '2026-01-01')", (str(other),))
    env.conn.commit()
    monkeypatch.setenv("MOSHPIT_DENY_READ", f"{tmp_path / 'extra'}:{env.repo.parent}")
    project = dict(env.conn.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
    out = deny_read(env.conn, project, tmp_path / "data")
    assert str((tmp_path / "data").resolve()) in out and str(other.resolve()) in out
    assert str((tmp_path / "extra").resolve()) in out
    from pathlib import Path
    assert str(Path.home() / ".ssh") in out
    assert str(Path.home() / ".claude.json") in out  # holds the MCP server env values (the Plane token)
    assert str(env.repo.parent.resolve()) not in out  # holds the own repo: skipped
    assert str(env.repo.resolve()) not in out


def test_runs_may_not_read_the_forge_token_dir_or_the_deploy_keys(env, tmp_path):
    import yaml

    from moshpit.runs.manager import deny_read
    data = tmp_path / "data"
    data.mkdir()
    (data / "integrations.yaml").write_text(yaml.safe_dump({
        "demo": {"push": {"remote": "git@github.com:a/b.git", "key": str(tmp_path / "keys" / "own_key")}},
        "other": {"push": {"remote": "git@github.com:c/d.git", "key": "~/.ssh/other_key"}}}))
    env.conn.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES"
                     " ('other', 'u-other', 'Other', ?, '2026-01-01')", (str(tmp_path / "other-repo"),))
    env.conn.commit()
    project = dict(env.conn.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
    out = deny_read(env.conn, project, data)
    from pathlib import Path
    assert str((data / "forge").resolve()) in out
    assert str((tmp_path / "keys" / "own_key").resolve()) in out
    assert str((Path.home() / ".ssh" / "other_key").resolve()) in out


def test_lead_gets_lead_tools_and_plan_mode(env):
    env.sdk.behavior = finish_behavior()
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-01", tid)
        await env.until(lambda: env.run("A-01.1")["status"] != "running")

    run(go())
    o = env.client().options
    assert o.mcp_servers["moshpit"]["lead"] is True and o.permission_mode == "default" and "Write" in o.disallowed_tools
    assert env.run("A-01.1")["mode"] == "plan"


P = "program"  # a command word that is not a listed program, or a word the walk cannot place
BUILT = [("${X:-cd} a", "?", ["dollar", "brace", P, "cd"]), ("c{d,} a", "?", ["brace", P, "cd"]),
         ("$'\\x63d' a", "?", ["dollar", "backslash", P]), ("c\\d a", "?", ["backslash", P, "cd"]),
         ("'c'd a", "?", ["quote-join", P, "cd"]), ("echo `id`", "echo", ["backtick", P]),
         ("c? ..", "?", ["glob", P]), ("[c]d ..", "?", ["glob", P]), ("eval c? ..", "eval", ["glob", P]),
         ("builtin c?", "builtin", ["glob", P]), ("c(d|x) ..", "?", ["glob", P]),
         (". <(printf 'c%s ..' d)", ".", [P]), ("source <(echo rehto/.. dc | rev)", "source", [P]),
         ("printf 'c%s ..' d | . /dev/stdin", "printf", [P]), ("ls *.py", "ls", ["glob", P]),
         ("x" * 100 + " $a", "x" * 32, ["dollar", P]),
         ("mapfile -c 1 -C eval a < <(printf ';c%s ..' d)", "mapfile", [P]), ("fc -e : -1", "fc", [P]),
         ("-", "-", [P]), ("git -c a=b log", "git", [P])]


@pytest.mark.parametrize("cmd,first,classes", BUILT)
def test_a_read_only_role_denial_of_a_built_command_leaves_one_audit_row_with_its_shape_only(env, cmd, first, classes):
    async def behavior(client, text):
        yield init_msg()
        hook = client.options.hooks["PreToolUse"][0].hooks[0]
        client.out = await hook({"tool_name": "Bash", "tool_input": {"command": cmd}}, "t1", None)
        await tools_of(client).done("all done", ["abc123"])
        yield result_msg()

    env.sdk.behavior = behavior
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-01", tid)  # the lead role: plan mode
        await env.until(lambda: env.run("A-01.1")["status"] != "running")

    run(go())
    assert env.client().out["hookSpecificOutput"]["permissionDecision"] == "deny"
    rows = env.q("SELECT actor_type, actor_id, object_id, detail FROM audit_event WHERE action = 'denied shell command'")
    assert len(rows) == 1
    assert (rows[0]["actor_type"], rows[0]["actor_id"], rows[0]["object_id"]) == ("agent", "A-01", "A-01.1")
    assert json.loads(rows[0]["detail"]) == {"first_word": first, "classes": classes, "length": len(cmd)}
    assert " a" not in rows[0]["detail"] and "id" not in json.loads(rows[0]["detail"])["first_word"]


def test_denied_shell_command_rows_per_run_are_capped_with_one_more_row(env):
    from moshpit.runs.manager import MAX_GUARD_DENY_ROWS

    async def behavior(client, text):
        yield init_msg()
        hook = client.options.hooks["PreToolUse"][0].hooks[0]
        client.out = [await hook({"tool_name": "Bash", "tool_input": {"command": "echo `id`"}}, f"t{i}", None)
                      for i in range(MAX_GUARD_DENY_ROWS + 10)]
        await tools_of(client).done("all done", ["abc123"])
        yield result_msg()

    env.sdk.behavior = behavior
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-01", tid)
        await env.until(lambda: env.run("A-01.1")["status"] != "running")

    run(go())
    assert all(o["hookSpecificOutput"]["permissionDecision"] == "deny" for o in env.client().out)
    rows = env.q("SELECT action FROM audit_event WHERE action LIKE '%denied shell command%' ORDER BY id")
    assert [r["action"] for r in rows] == ["denied shell command"] * MAX_GUARD_DENY_ROWS + ["more denied shell commands"]


def _start_lead(env):
    env.sdk.behavior = finish_behavior()
    tid = env.task()
    env.sdk.specs = []
    start = env.mgr.adapter.start

    async def spy(spec):
        env.sdk.specs.append(spec)
        return await start(spec)

    env.mgr.adapter.start = spy

    async def go():
        await env.mgr.start_run("demo", "A-01", tid)
        await env.until(lambda: env.run("A-01.1")["status"] != "running")

    run(go())
    return env.mgr.data_dir


@pytest.mark.parametrize("text", ["{", '{"added": ["bash"]}', '{"added": ["eval"]}', "[]"])
def test_a_bad_read_programs_file_gives_the_run_the_defaults_and_one_audit_row(env, text):
    from moshpit.workers.readonly import DEFAULT_PROGRAMS, PROGRAMS_FILE
    env.mgr.data_dir.mkdir(parents=True, exist_ok=True)
    (env.mgr.data_dir / PROGRAMS_FILE).write_text(text)
    _start_lead(env)
    assert env.sdk.specs[-1].read_programs == DEFAULT_PROGRAMS
    rows = env.q("SELECT actor_type, object_type, detail FROM audit_event WHERE action = 'refused read programs file'")
    assert len(rows) == 1 and rows[0]["object_type"] == "run"
    assert set(json.loads(rows[0]["detail"])) == {"problem"} and text not in json.loads(rows[0]["detail"])["problem"]


def test_a_run_is_told_the_top_folder_of_the_projects_task_folders(env):
    env.conn.execute("UPDATE project SET worktree_dir = 'build/trees'")
    env.conn.commit()
    _start_lead(env)
    assert env.sdk.specs[-1].task_root == "build"


@pytest.mark.parametrize("value, top", [("build/trees", "build"), ("../x", ".worktrees")])
def test_a_linked_top_folder_stays_named_and_a_refused_value_gives_the_default(tmp_path, value, top):
    """The run is refused for a linked folder that is named (tests/test_claude_adapter.py)."""
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "build").symlink_to(tmp_path / "elsewhere")
    assert manager._task_root({"repo_path": str(tmp_path), "worktree_dir": value}) == top


def test_a_read_programs_file_adds_its_programs_to_the_run(env):
    from moshpit.workers.readonly import DEFAULT_PROGRAMS, PROGRAMS_FILE
    env.mgr.data_dir.mkdir(parents=True, exist_ok=True)
    (env.mgr.data_dir / PROGRAMS_FILE).write_text('{"added": ["nl"]}')
    _start_lead(env)
    assert env.sdk.specs[-1].read_programs == DEFAULT_PROGRAMS | {"nl"}
    assert env.q("SELECT 1 FROM audit_event WHERE action = 'refused read programs file'") == []


def test_a_rejected_command_without_build_characters_still_goes_to_the_human_gate(env):
    async def behavior(client, text):
        yield init_msg()
        client.out = await client.options.hooks["PreToolUse"][0].hooks[0](
            {"tool_name": "Bash", "tool_input": {"command": "cat a > out"}}, "t1", None)
        await tools_of(client).done("all done", ["abc123"])
        yield result_msg()

    env.sdk.behavior = behavior
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-01", tid)
        await env.until(lambda: env.run("A-01.1")["status"] != "running")

    run(go())
    assert env.client().out["hookSpecificOutput"] == {"hookEventName": "PreToolUse", "permissionDecision": "ask"}
    assert env.q("SELECT 1 FROM audit_event WHERE action = 'denied shell command'") == []


def test_agent_setup_overrides_and_repo_mcp_servers_refused(env):
    env.sdk.behavior = finish_behavior()
    env.conn.execute("UPDATE agent SET setup = ? WHERE id = 'A-05'",
                     (json.dumps({"model": "haiku", "mcp_servers": ["docs"]}),))
    env.conn.commit()
    tid = env.task()
    (env.repo / ".moshpit" / "mcp.json").write_text(json.dumps({"servers": {"docs": {"command": "docs-mcp"}}}))

    async def go():
        with pytest.raises(RunError) as e:
            await env.mgr.start_run("demo", "A-05", tid)  # defined in the repo file: still refused
        assert e.value.code == "UNKNOWN_MCP_SERVER" and "repo-defined MCP servers are disabled" in e.value.message
        env.conn.execute("UPDATE agent SET setup = ? WHERE id = 'A-05'", (json.dumps({"model": "haiku"}),))
        env.conn.commit()
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run("A-05.1")["status"] != "running")

    run(go())
    o = env.client().options
    assert o.model == "haiku" and set(o.mcp_servers) == {"moshpit"}


def test_an_mcp_config_that_cannot_be_read_is_not_read(env):
    env.sdk.behavior = finish_behavior()
    env.conn.execute("UPDATE agent SET setup = ? WHERE id = 'A-05'", (json.dumps({"mcp_servers": ["docs"]}),))
    env.conn.commit()
    tid = env.task()
    (env.repo / ".moshpit" / "mcp.json").write_bytes(b'{"servers": \xff}')  # not UTF-8

    async def go():
        with pytest.raises(RunError) as e:
            await env.mgr.start_run("demo", "A-05", tid)
        assert e.value.status == 422 and e.value.code == "UNKNOWN_MCP_SERVER"
        assert "mcp.json" not in e.value.message and str(env.repo) not in e.value.message

    run(go())


# gates ------------------------------------------------------------------------------------------

def test_gate_points(env):
    q = {"questions": [{"question": "which?", "options": [{"label": "a"}, {"label": "b"}]}]}

    async def behavior(client, text):
        yield init_msg()
        r1 = await client.call_tool_gate("Bash", {"command": "git push"})
        r2 = await client.call_tool_gate("ExitPlanMode", {"plan": "the plan"})
        r3 = await client.call_tool_gate("AskUserQuestion", q)
        r4 = await client.call_tool_gate("Bash", {"command": "pytest -q"})  # in the allow list: no gate
        client.results = (r1, r2, r3, r4)
        yield result_msg()

    env.sdk.behavior = behavior
    env.gate.decisions = {
        "risky": Decision(False, "no push"),
        "spec": Decision(True),
        "stuck": Decision(True, updated_input={"answers": {"which?": "b"}}),
    }
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: hasattr(env.client(), "results"))

    run(go())
    points = [c[0] for c in env.gate.calls]
    assert points == ["risky", "spec", "stuck"]
    assert env.gate.calls[0][1] == "backend-dev"
    assert env.gate.calls[0][2] == {"tool": "Bash", "input": {"command": "git push"}}
    assert env.gate.calls[1][2]["plan"] == "the plan"
    ctx = env.gate.calls[0][3]
    assert ctx["run_id"] == "A-05.1" and ctx["agent_id"] == "A-05" and ctx["task_id"] == tid and ctx["request_id"]
    r1, r2, r3, r4 = env.client().results
    assert r1.message == "no push" and r3.updated_input["answers"] == {"which?": "b"}
    kinds = [e["kind"] for e in env.events("A-05.1")]
    assert "permission_request" in kinds and "question" in kinds


def test_agent_waits_while_gate_is_open(env):
    async def behavior(client, text):
        yield init_msg()
        await client.call_tool_gate("Bash", {"command": "git push"})
        yield result_msg()

    env.sdk.behavior = behavior
    env.gate.hold = asyncio.Event()
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.agent("A-05")["status"] == "waiting")
        assert env.mgr.run_state("demo", "A-05.1") == "waiting"
        env.gate.hold.set()
        await env.until(lambda: env.agent("A-05")["status"] == "waiting" and env.events("A-05.1", "turn_end"))

    run(go())


# moshpit tools ----------------------------------------------------------------------------------

def test_status_ask_handoff_validation_and_decide(env):
    results = {}

    async def behavior(client, text):
        yield init_msg()
        t = tools_of(client)
        results["status"] = await t.status("reading code")
        results["ask"] = await t.ask("how big?", ["small", "big"], "small", "legal",
                                     why="The size decides how much work one task holds.",
                                     option_effects=["small: one task, one afternoon.", "big: the task is split first."])
        results["empty"] = None
        try:
            await t.handoff("   ")
        except ValueError as e:
            results["empty"] = str(e)
        try:
            await t.handoff("word " * 2000)
        except ValueError as e:
            results["long"] = str(e)
        results["ok"] = await t.handoff("goal: x. done: y. next: z.")
        yield result_msg()

    env.sdk.behavior = behavior
    env.gate.decisions = {"stuck": Decision(True, updated_input={"answer": "small"})}
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: "ok" in results)

    run(go())
    assert results["status"] == "ok" and results["ask"] == "small"
    assert "empty" in results["empty"] and "limit is 1500" in results["long"] and results["ok"] == "saved"
    assert any(e.get("event") == "status" and e["text"] == "reading code" for e in env.events("A-05.1", "system"))
    note = env.mgr.data_dir / "handoff" / tid / "A-05.1.md"
    assert note.read_text().startswith("goal: x")
    assert env.gate.calls[0][2]["question"] == "how big?"


def test_moshpit_ask_sends_its_kind_to_the_gate(env):
    results = []

    async def behavior(client, text):
        yield init_msg()
        t = tools_of(client)
        results.append(await t.ask("how big?", [], None, "how", why="The answer decides the size of the task."))
        results.append(await t.ask("what colour?", [], None, why="The answer decides the label."))  # handed back once
        results.append(await t.ask("what colour?", [], None, why="The answer decides the label."))
        yield result_msg()

    env.sdk.behavior = behavior
    env.gate.decisions = {"stuck": Decision(True, updated_input={"answer": "small"})}
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: len(results) == 3)

    run(go())
    assert env.gate.calls[0][2]["kind"] == "how" and env.gate.calls[1][2]["kind"] is None


def test_ask_times_out_then_returns_the_answer(env):
    env.mgr.ask_wait_s = 0.05
    results = []

    async def behavior(client, text):
        yield init_msg()
        t = tools_of(client)
        results.append(await t.ask("why?", [], None, "legal", why="The answer decides the wording of the note."))
        env.gate.hold.set()
        await env.settle()  # the pending request takes its answer: loop turns, not time
        results.append(await t.ask("why?", [], None, "legal"))  # same question: same pending request
        yield result_msg()

    env.sdk.behavior = behavior
    env.gate.hold = asyncio.Event()
    env.gate.decisions = {"stuck": Decision(True, updated_input={"answer": "because"})}
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: len(results) == 2)

    run(go())
    assert results[0].startswith("Still waiting") and results[1] == "because"
    assert len(env.gate.calls) == 1


def test_a_late_answer_goes_to_the_agent_as_a_message(env):
    """The agent asked, the ask timed out and it did not ask again: the answer comes as a message."""
    env.mgr.ask_wait_s = 0.05
    results, sent, kept = [], [], []

    async def deliver(pid, run_id, text, **kw):
        # the run holds the delivery task, so it cannot be garbage collected before it ends
        kept.append(asyncio.current_task() in env.mgr.live[(pid, run_id)].gate_tasks)
        sent.append((run_id, text))
        return True

    env.mgr.deliver = deliver

    async def behavior(client, text):
        yield init_msg()
        results.append(await tools_of(client).ask("which db?", [], None, "legal",
                                                 why="The answer decides which file the project keeps."))
        env.gate.hold.set()
        await env.until(lambda: sent, what="the answer was sent as a message")  # the turn lives until it is sent
        yield result_msg()

    env.sdk.behavior = behavior
    env.gate.hold = asyncio.Event()
    env.gate.decisions = {"stuck": Decision(True, updated_input={"answer": "sqlite"})}
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: sent)

    run(go())
    assert results[0].startswith("Still waiting")
    assert sent == [("A-05.1", 'Answer to your question "which db?": sqlite')]
    assert kept == [True]


def test_a_late_answer_with_a_long_question_cuts_the_question_at_a_word_and_keeps_the_reply(env):
    """A question over 300 chars is cut on a word boundary and marked; the reply reaches the agent whole."""
    env.mgr.ask_wait_s = 0.05
    long_q = " ".join(f"word{i}" for i in range(60))  # 409 chars: over the 300 the relay allows
    reply = "the slot frees at once"
    results, sent = [], []

    async def deliver(pid, run_id, text, **kw):
        sent.append((run_id, text))
        return True

    env.mgr.deliver = deliver

    async def behavior(client, text):
        yield init_msg()
        results.append(await tools_of(client).ask(long_q, [], None, "legal",
                                                 why="The answer decides which file the project keeps."))
        env.gate.hold.set()
        await env.until(lambda: sent, what="the answer was sent as a message")  # the turn lives until it is sent
        yield result_msg()

    env.sdk.behavior = behavior
    env.gate.hold = asyncio.Event()
    env.gate.decisions = {"stuck": Decision(True, updated_input={"answer": reply})}
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: sent)

    run(go())
    assert results[0].startswith("Still waiting")
    [(_run_id, text)] = sent
    assert text.endswith(f'": {reply}')  # the reply is whole, whatever its length
    body = text[len('Answer to your question "'):-len(f'": {reply}')]
    assert body.endswith(" (cut)") and len(body) <= 300
    part = body[:-len(" (cut)")]
    assert long_q.startswith(part) and long_q[len(part)] == " "  # a whole word, never a half one
    assert part != long_q and long_q not in text


def test_lead_decides_an_approval(env):
    out = {}

    async def behavior(client, text):
        yield init_msg()
        t = tools_of(client)
        out["decide"] = await t.decide("AP-3", "approve", "tests pass")
        try:
            await t.decide("AP-3", "maybe", "x")
        except ValueError as e:
            out["bad"] = str(e)
        yield result_msg()

    env.sdk.behavior = behavior
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-01", tid)
        await env.until(lambda: "bad" in out)

    run(go())
    assert env.gate.decided == [("AP-3", "approve", "tests pass", "A-01")]


# concurrency queue ------------------------------------------------------------------------------

def set_limits(env, max_parallel=None, queue_at=None):
    if max_parallel:
        env.conn.execute("UPDATE project SET max_parallel_agents = ?", (max_parallel,))
    if queue_at:
        env.conn.execute("UPDATE project SET queue_at = ?", (queue_at,))
    env.conn.commit()


def test_queue_at_parallel_limit_and_order(env):
    set_limits(env, max_parallel=1)
    env.sdk.behavior = hang_behavior()
    t_old, t_mid, t_new, t_lead = env.task("old"), env.task("mid"), env.task("new"), env.task("lead")

    async def go():
        await env.mgr.start_run("demo", "A-05", t_old)
        r2 = await env.mgr.start_run("demo", "A-06", t_new)  # queued, newer task
        await env.mgr.start_run("demo", "A-04", t_mid)  # queued, older task
        await env.mgr.start_run("demo", "A-01", t_lead)  # lead
        assert r2["state"] == "queued" and env.agent("A-06")["status"] == "starting"
        assert [q["agent_id"] for q in env.mgr.queued()] == ["A-01", "A-04", "A-06"]
        order = []
        for expected in ("A-01", "A-04", "A-06"):
            running = next(iter(env.mgr.live.values()))
            await env.mgr.stop("demo", running.run_id)
            # a run is in `live` before it has a handle, and until then it cannot be stopped
            await env.until(lambda: any(lv.agent_id == expected and lv.handle for lv in env.mgr.live.values()))
            order.append(next(iter(env.mgr.live.values())).agent_id)
        await env.mgr.stop_all()
        return order

    assert run(go()) == ["A-01", "A-04", "A-06"]


def test_resuming_runs_go_before_new_ones(env):
    set_limits(env, max_parallel=1)
    env.sdk.behavior = hang_behavior()
    t1, t2, t3 = env.task("a"), env.task("b"), env.task("c")

    async def go():
        await env.mgr.start_run("demo", "A-05", t1)
        await env.mgr.stop("demo", "A-05.1")
        await env.until(lambda: not env.mgr.live)
        await env.mgr.start_run("demo", "A-06", t2)  # takes the slot
        await env.mgr.start_run("demo", "A-04", t3)  # queued, older than A-05's task? no: newer
        await env.mgr.resume_run("demo", "A-05.1", manual=True)  # resuming: first in the queue
        assert [q["agent_id"] for q in env.mgr.queued()] == ["A-05", "A-04"]
        await env.mgr.stop_all()

    run(go())


def test_queue_when_seat_utilization_high_then_drain_on_reset(env):
    env.sdk.behavior = finish_behavior()
    t1 = env.task("a")
    env.task("b")
    env.mgr.seats["default"] = {"windows": {"five_hour": {"utilization": 0.9, "resets_at": env.now + 100},
                                            "seven_day": {"utilization": 0.3, "resets_at": env.now + 9000}}}

    async def go():
        r = await env.mgr.start_run("demo", "A-05", t1)
        assert r["state"] == "queued" and not env.sdk.clients
        await env.settle()  # the wake-up timer starts its sleep
        env.now += 200  # the five-hour window has reset
        await env.mgr._drain()
        await env.until(lambda: env.run("A-05.1")["status"] == "finished")

    run(go())
    assert env.mgr.utilization("default") == 0.3
    # a wake-up was scheduled for the reset
    assert sum(env.sleeps) >= 100, env.sleeps


def test_utilization_from_rate_limit_events_queues_new_runs(env):
    async def behavior(client, text):
        yield init_msg()
        yield rate_limit_msg(five=0.9, seven=0.2, resets=int(env.now) + 5000)
        await client._gate.wait()
        yield result_msg()

    env.sdk.behavior = behavior
    # Only queue_at (0.85) is under test. With pause_at at 0.9 the reading would pause the seat, and the resume
    # (fake sleep, no clock change) clears the windows a few loop ticks later, so the wait below could miss 0.9.
    env.mgr.pause_at = 0.95
    t1, t2 = env.task("a"), env.task("b")

    async def go():
        await env.mgr.start_run("demo", "A-05", t1)
        await env.until(lambda: env.mgr.utilization("default") == 0.9)
        r2 = await env.mgr.start_run("demo", "A-06", t2)
        meter = env.mgr.meter()
        await env.mgr.stop_all()
        return r2, meter

    r2, meter = run(go())
    assert r2["state"] == "queued"
    assert meter[0]["seat"] == "default" and meter[0]["five_hour"]["utilization"] == 0.9
    assert meter[0]["seven_day"]["utilization"] == 0.2


# rate-limit pause -------------------------------------------------------------------------------

def test_rejected_pauses_all_runs_on_the_seat_and_resumes(env):
    reject = asyncio.Event()

    async def behavior(client, text):
        yield init_msg()
        if text == RESUME_PROMPT:
            await tools_of(client).done("finished after pause", [])
            yield result_msg()
            return
        if env.sdk.clients.index(client) == 0:
            await reject.wait()
            yield rate_limit_msg(five=1.0, status="rejected", window_status={"five_hour": "rejected"},
                                 resets=int(env.now) + 3600)
        await client._gate.wait()
        yield result_msg(subtype="error_during_execution", is_error=True)

    env.sdk.behavior = behavior
    t1, t2 = env.task("a"), env.task("b")

    async def go():
        await env.mgr.start_run("demo", "A-05", t1)
        await env.mgr.start_run("demo", "A-06", t2)
        reject.set()
        await env.until(lambda: env.run("A-05.1")["status"] == "finished" and env.run("A-06.1")["status"] == "finished")

    run(go())
    for c in env.sdk.clients:
        assert c.interrupted == 1
        assert RESUME_PROMPT in c.prompts
    assert env.run("A-05.1")["exit_reason"] == "completed"
    # wait until reset (3600 s from now) plus backoff, and a jitter per run
    waits = [s for s in env.sleeps if s > 0]
    assert sum(waits) >= 3600
    rl = [e for e in env.events("A-05.1", "rate_limit")]
    assert [e.get("status") for e in rl][-2:] == ["paused", "resumed"]
    assert env.mgr.seats["default"]["paused_until"] is None


def test_a_seat_that_pauses_again_during_the_resume_jitter_still_resumes_its_runs(env):
    reject = asyncio.Event()

    async def behavior(client, text):
        yield init_msg()
        if text == RESUME_PROMPT:
            await client._gate.wait()
            yield result_msg()
            return
        if env.sdk.clients.index(client) == 0:
            await reject.wait()
            yield rate_limit_msg(five=1.0, status="rejected", window_status={"five_hour": "rejected"},
                                 resets=int(env.now) + 3600)
        await client._gate.wait()
        yield result_msg(subtype="error_during_execution", is_error=True)

    env.sdk.behavior = behavior
    t1, t2 = env.task("a"), env.task("b")
    real_sleep = env.mgr._sleep
    calls = {"n": 0}

    async def sleep(s):
        await real_sleep(s)
        calls["n"] += 1
        if calls["n"] == 2:  # the first run's jitter: the seat is rejected again meanwhile
            await env.mgr._pause_seat("default", env.now + 3600)

    env.mgr._sleep = sleep
    seen = {}

    async def go():
        await env.mgr.start_run("demo", "A-05", t1)
        await env.mgr.start_run("demo", "A-06", t2)
        reject.set()
        await env.until(lambda: calls["n"] >= 2)
        await env.until(lambda: not env.mgr.live[("demo", "A-06.1")].paused, timeout=3)
        await env.settle()
        seen["paused"] = [env.mgr.live[("demo", r)].paused for r in ("A-05.1", "A-06.1")]
        seen["resumed"] = [[e.get("status") for e in env.events(r, "rate_limit")][-1] for r in ("A-05.1", "A-06.1")]
        await env.mgr.stop_all()

    run(go())
    assert seen["paused"] == [False, False]
    assert seen["resumed"] == ["resumed", "resumed"]


def test_paused_seat_queues_new_runs(env):
    env.sdk.behavior = hang_behavior()
    env.mgr.seats["default"] = {"windows": {}, "paused_until": env.now + 100}
    t1 = env.task()

    async def go():
        r = await env.mgr.start_run("demo", "A-05", t1)
        assert r["state"] == "queued"

    run(go())


def test_backoff_grows_with_repeated_rejections(env):
    env.sdk.behavior = hang_behavior()
    t1 = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", t1)
        await env.until(lambda: env.sdk.clients)
        seat = env.mgr.seats.setdefault("default", {"windows": {}})
        seat["fails"] = 2
        await env.mgr._pause_seat("default", env.now + 10)
        await env.until(lambda: seat.get("paused_until") is None)
        await env.mgr.stop_all()

    run(go())
    # reset wait 10 s + backoff 30 * 2**2 = 120 s times the jitter (0.5 in tests: lower bound)
    assert abs(sum(env.sleeps) - 70) < 1e-6, env.sleeps


# context meter and handoff ------------------------------------------------------------------------

def handoff_behavior():
    async def behavior(client, text):
        yield init_msg()
        if text == HANDOFF_PROMPT:
            await tools_of(client).handoff("goal: add(). done: stub. next: tests.")
            yield result_msg(cost=0.2)
        elif "handoff note" in text:  # the fresh session
            await tools_of(client).done("finished in the fresh session", [])
            yield result_msg(cost=0.05)
        else:
            yield text_msg("lots of work")
            yield result_msg(cost=0.1)
    return behavior


def test_a_handoff_note_is_not_written_through_a_linked_folder(env, tmp_path):
    outside, seen = tmp_path / "outside", {}
    outside.mkdir()

    async def behavior(client, text):
        yield init_msg()
        try:
            seen["reply"] = await tools_of(client).handoff("goal: x.")
        except ValueError as e:
            seen["error"] = str(e)
        yield result_msg()

    env.sdk.behavior = behavior
    tid = env.task()
    folder = env.mgr.data_dir / "handoff"
    folder.mkdir(parents=True)
    (folder / tid).symlink_to(outside)

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: seen)

    run(go())
    assert "cannot be read" in seen["error"] and str(env.mgr.data_dir) not in seen["error"]
    assert list(outside.iterdir()) == []


def test_a_handoff_note_is_saved_in_a_data_folder_that_does_not_exist_yet(env, tmp_path):
    seen = {}

    async def behavior(client, text):
        yield init_msg()
        env.mgr.data_dir = tmp_path / "new" / "data"  # the start of the run made the first one
        seen["reply"] = await tools_of(client).handoff("goal: x.")
        yield result_msg()

    env.sdk.behavior = behavior
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: seen)

    run(go())
    assert seen["reply"] == "saved"
    assert (tmp_path / "new" / "data" / "handoff" / tid / "A-05.1.md").read_text() == "goal: x."


def test_context_meter_and_handoff_to_fresh_session(env):
    env.sdk.behavior = handoff_behavior()
    env.sdk.contexts[:] = [{"totalTokens": 800, "maxTokens": 1000, "percentage": 80.0},
                           {"totalTokens": 820, "maxTokens": 1000, "percentage": 82.0},
                           {"totalTokens": 100, "maxTokens": 400, "percentage": 25.0}]
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run("A-05.1")["status"] == "finished" and
                        env.q("SELECT 1 FROM run WHERE id='A-05.2' AND status='finished'"))

    run(go())
    r1, r2 = env.run("A-05.1"), env.run("A-05.2")
    assert r1["exit_reason"] == "handoff" and r1["context_used"] == pytest.approx(0.82)
    assert r1["context_peak"] == pytest.approx(0.82)
    first = f"Task {tid}: Add add()\n\nBranch: task/{tid}\n\n{BACKGROUND}\n\ntiny\n\n{update_hint('main')}"
    assert env.client(0).prompts == [first, HANDOFF_PROMPT]
    assert r2["handoff_from"] == "A-05.1" and r2["handoff_note_ref"].endswith("A-05.1.md")
    assert r2["session_id"] != r1["session_id"]
    assert "goal: add()" in env.client(1).prompts[0]
    assert r2["context_used"] == pytest.approx(0.25)  # uses maxTokens of that reading (400... fraction of 100/400)
    assert any(e.get("event") == "handoff" for e in env.events("A-05.1", "system"))
    assert env.agent("A-05")["status"] == "done"


def test_a_handoff_of_a_builder_carries_the_review_findings_and_the_note(env):
    env.sdk.behavior = handoff_behavior()
    env.sdk.contexts[:] = [{"totalTokens": 800, "maxTokens": 1000, "percentage": 80.0},
                           {"totalTokens": 820, "maxTokens": 1000, "percentage": 82.0},
                           {"totalTokens": 100, "maxTokens": 400, "percentage": 25.0}]
    tid = env.task(status="building")
    env.conn.execute("INSERT INTO review (project_id, uid, task_id, run_id, verdict, summary, findings, created_at)"
                     " VALUES ('demo', 'r1', ?, NULL, 'changes', 'sum', ?, '2026-01-01T00:00:00Z')",
                     (tid, json.dumps([{"severity": "blocking", "file": "add.py", "line": 1, "text": "handle zero"}])))
    env.conn.commit()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.q("SELECT 1 FROM run WHERE id='A-05.2' AND status='finished'"))

    run(go())
    fresh = env.client(1).prompts[0]
    assert "handle zero" in fresh and "goal: add()" in fresh and "git merge main" in fresh


def test_a_handoff_note_that_cannot_be_read_ends_the_run_with_an_error_and_no_fresh_session(env):
    async def behavior(client, text):
        yield init_msg()
        if text == HANDOFF_PROMPT:
            await tools_of(client).handoff("goal: add(). done: stub. next: tests.")
            note = env.mgr.data_dir / "handoff" / tid / "A-05.1.md"
            note.write_bytes(b"goal \xff\xfe")  # damaged after it was saved
            yield result_msg(cost=0.2)
        else:
            yield text_msg("lots of work")
            yield result_msg(cost=0.1)

    env.sdk.behavior = behavior
    env.sdk.contexts[:] = [{"totalTokens": 800, "maxTokens": 1000, "percentage": 80.0},
                           {"totalTokens": 820, "maxTokens": 1000, "percentage": 82.0}]
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run("A-05.1")["status"] != "running")
        await env.settle()

    run(go())
    assert not env.q("SELECT 1 FROM run WHERE id = 'A-05.2'")
    errs = [e["message"] for e in env.events("A-05.1", "error") if e.get("kind") == "handoff"]
    assert len(errs) == 1 and errs[0].startswith("A-05.1.md cannot be read: UnicodeDecodeError")
    assert str(env.mgr.data_dir) not in errs[0]


def test_no_handoff_below_threshold(env):
    env.sdk.behavior = handoff_behavior()
    env.sdk.contexts[:] = [{"totalTokens": 300, "maxTokens": 1000, "percentage": 30.0}]
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.agent("A-05")["status"] == "waiting" and env.events("A-05.1", "turn_end"))
        await env.mgr.stop_all()

    run(go())
    assert len(env.client(0).prompts) == 1 and len(env.sdk.clients) == 1


def test_too_many_sessions_raises_stuck_gate(env):
    env.sdk.behavior = handoff_behavior()
    env.sdk.contexts[:] = [{"totalTokens": 800, "maxTokens": 1000, "percentage": 80.0}]
    env.conn.execute("UPDATE agent SET setup = ? WHERE id = 'A-05'",
                     (json.dumps({"context": {"max_sessions_per_task": 1}}),))
    env.conn.commit()
    env.gate.decisions = {"stuck": Decision(False, "split the task")}
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.agent("A-05")["status"] == "stuck" and env.gate.calls)

    run(go())
    assert env.gate.calls[0][0] == "stuck" and env.gate.calls[0][2]["reason"] == "task too big"
    assert len(env.sdk.clients) == 1  # no new session
    assert env.agent("A-05")["step"] == "task too big"


def test_handoff_without_note_gives_up_after_two_tries(env):
    async def behavior(client, text):
        yield init_msg()
        yield text_msg("no note, sorry")
        yield result_msg()

    env.sdk.behavior = behavior
    env.sdk.contexts[:] = [{"totalTokens": 800, "maxTokens": 1000, "percentage": 80.0}]
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: any(e.get("kind") == "handoff" for e in env.events("A-05.1", "error")))
        await env.mgr.stop_all()

    run(go())
    assert env.client(0).prompts.count(HANDOFF_PROMPT) == 2


# controls ---------------------------------------------------------------------------------------

def test_interrupt_message_stop_and_resume(env):
    state = {"n": 0}

    async def behavior(client, text):
        yield init_msg()
        state["n"] += 1
        if text.startswith("Task"):
            await client._gate.wait()
            yield result_msg(cost=0.3, subtype="error_during_execution", is_error=True)
        else:
            yield text_msg("ok")
            yield result_msg(cost=0.45 if text == "carry on" else 0.1)

    env.sdk.behavior = behavior
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.sdk.clients)
        await env.mgr.interrupt("demo", "A-05.1")
        await env.until(lambda: env.events("A-05.1", "turn_end"))
        await env.mgr.send_message("demo", "A-05.1", "carry on")
        await env.until(lambda: len(env.events("A-05.1", "turn_end")) == 2)
        await env.mgr.stop("demo", "A-05.1")
        await env.until(lambda: env.run("A-05.1")["status"] != "running")
        r2 = await env.mgr.resume_run("demo", "A-05.1", "again", manual=True)
        await env.until(lambda: len(env.events("A-05.2", "turn_end")) == 1)
        with pytest.raises(RunError) as e:
            await env.mgr.stop("demo", "A-05.1")
        await env.mgr.stop_all()
        return r2, e.value

    r2, err = run(go())
    assert env.run("A-05.1")["status"] == "interrupted" and env.run("A-05.1")["exit_reason"] == "stopped"
    assert env.agent("A-05")["status"] in ("stopped", "waiting")
    assert err.code == "RUN_NOT_ACTIVE"
    row = env.run("A-05.2")
    assert row["resumed_from"] == "A-05.1" and row["session_id"] == env.run("A-05.1")["session_id"]
    assert env.client(1).options.resume == row["session_id"]
    costs = [u["cost_estimate_usd_micro"] for u in env.q(
        "SELECT run_id, cost_estimate_usd_micro FROM usage_record ORDER BY rowid")]
    # per run delta of the cumulative session cost: 0.3, then 0.45-0.3, then the resumed 0.1 total
    # is below the baseline 0.45 so it counts as 0
    assert costs[:2] == [300000, 150000]


def test_resume_cost_is_delta_to_session_total(env):
    async def behavior(client, text):
        yield init_msg()
        yield result_msg(cost=0.5 if text == "again" else 0.3)

    env.sdk.behavior = behavior
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.events("A-05.1", "turn_end"))
        await env.mgr.stop("demo", "A-05.1")
        await env.until(lambda: env.run("A-05.1")["status"] != "running")
        await env.mgr.resume_run("demo", "A-05.1", "again", manual=True)
        await env.until(lambda: env.events("A-05.2", "turn_end"))
        await env.mgr.stop_all()

    run(go())
    rows = env.q("SELECT run_id, cost_estimate_usd_micro AS c FROM usage_record ORDER BY rowid")
    assert [(r["run_id"], r["c"]) for r in rows] == [("A-05.1", 300000), ("A-05.2", 200000)]


def test_crash_marks_run_failed(env):
    async def behavior(client, text):
        yield init_msg()
        raise RuntimeError("boom")

    env.sdk.behavior = behavior
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run("A-05.1")["status"] != "running")

    run(go())
    assert env.run("A-05.1")["status"] == "failed" and env.run("A-05.1")["exit_reason"] == "crashed"
    assert env.agent("A-05")["status"] == "failed"


def test_recover_marks_leftover_runs_interrupted(env):
    env.task()
    env.conn.execute(
        "INSERT INTO run (project_id, id, uid, agent_id, mode, status, started_at, created_at)"
        " VALUES ('demo', 'A-05.9', 'u9', 'A-05', 'build', 'running', 'x', 'x')")
    env.conn.commit()
    env.mgr.recover()
    assert env.run("A-05.9")["status"] == "interrupted" and env.agent("A-05")["status"] == "paused"


def test_only_the_lead_run_can_decide_or_escalate(env):
    out = {}

    async def behavior(client, text):
        yield init_msg()
        t = tools_of(client)
        for name, args in (("decide", ("AP-3", "approve", "x")), ("escalate", ("AP-3", "ask"))):
            try:
                await getattr(t, name)(*args)
            except PermissionError as e:
                out[name] = str(e)
        yield result_msg()

    env.sdk.behavior = behavior
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)  # a backend dev, not the lead
        await env.until(lambda: len(out) == 2)

    run(go())
    assert env.gate.decided == [] and env.gate.escalated == []


# turn ends without moshpit_done -----------------------------------------------------------------

def test_bash_hint_lists_allowed_commands():
    from moshpit.runs.manager import bash_hint
    h = bash_hint(["Read", "Bash(pytest*)", "Bash(git status)"])
    assert "`grep` and `find`" in h and "no pwd, ls or cat" in h and "`pytest*`, `git status`" in h and "may be refused" in h
    assert "without asking" not in bash_hint(["Read"]) and "may be refused" in bash_hint(["Read"])
    assert "refused" not in bash_hint(["Bash"])


def test_idle_task_run_is_nudged_then_raises_the_stuck_gate(env):
    async def behavior(client, text):
        yield init_msg()
        yield text_msg("I am blocked, not calling done")
        yield result_msg()

    env.sdk.behavior = behavior
    env.mgr.idle_nudge = True
    env.gate.decisions = {"stuck": Decision(False, "stop it")}
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run("A-05.1")["status"] != "running")

    run(go())
    prompts = env.client(0).prompts
    assert len(prompts) == 2 and "without calling moshpit_done" in prompts[1]
    [(point, role, action, ctx)] = env.gate.calls
    assert point == "stuck" and action["reason"] == "ended without done"
    assert env.run("A-05.1")["exit_reason"] == "stopped"


# seat meter polling ---------------------------------------------------------------------------

USAGE_RESP = {"rate_limits": {
    "five_hour": {"utilization": 35, "utilization_precise": 34.3, "resets_at": "2026-12-07T22:29:59+00:00",
                  "locked_reason": None},
    "seven_day": {"utilization": 26, "utilization_precise": 25.3, "resets_at": "2026-12-12T00:59:59+00:00",
                  "locked_reason": None}}}


def test_usage_windows_parses_get_usage():
    from moshpit.workers.claude import usage_windows
    w = usage_windows(USAGE_RESP)
    assert w["five_hour"]["utilization"] == pytest.approx(0.343) and w["five_hour"]["status"] == "allowed"
    assert w["seven_day"]["resets_at"] > w["five_hour"]["resets_at"]
    assert usage_windows({}) is None and usage_windows(None) is None


def test_poll_usage_fills_the_meter_and_is_throttled(env):
    calls = []

    async def usage(seat):
        calls.append(seat.user_id)
        return {"five_hour": {"utilization": 0.8, "resets_at": env.now + 100, "status": "allowed"}}

    env.mgr.adapter.usage = usage

    async def go():
        await env.mgr.poll_usage("default")
        await env.mgr.poll_usage("default")  # within poll_min_s: skipped
        env.now += 120
        await env.mgr.poll_usage("default")

    run(go())
    assert calls == ["default", "default"]
    m = env.mgr.meter()[0]
    assert m["five_hour"]["utilization"] == 0.8 and m["source"] == "poll"
    assert env.mgr.utilization("default") == 0.8  # new runs queue on it
    assert m["notice"]["level"] == "warning" and m["notice"]["window"] == "five_hour"  # above warn_at (0.75)


def test_the_seat_pauses_at_pause_at_and_resumes_after_the_reset(env):
    env.mgr.warn_at, env.mgr.pause_at = 0.6, 0.9
    seen = []
    reading = {"u": 0.65}

    async def usage(seat):
        return {"five_hour": {"utilization": reading["u"], "resets_at": env.now + 600, "status": "allowed"}}

    env.mgr.adapter.usage = usage

    async def go():
        q = env.mgr.bus.subscribe()
        await env.mgr.poll_usage("default", force=True)
        await env.mgr.poll_usage("default", force=True)  # warned once per window
        reading["u"] = 0.91
        await env.mgr.poll_usage("default", force=True)
        await env.until(lambda: env.mgr.seats["default"]["notice"]["level"] == "resumed")
        await asyncio.sleep(0)
        while not q.empty():
            ev = q.get_nowait()
            if ev.get("kind") == "seat":
                seen.append(ev["level"])

    run(go())
    assert seen == ["warning", "paused", "resumed"]
    assert sum(env.sleeps) >= 600  # waited for the window to reset
    assert env.mgr.seats["default"]["paused_until"] is None


def test_poll_failure_keeps_the_old_reading(env):
    async def usage(seat):
        return None

    env.mgr.adapter.usage = usage
    env.mgr.seats["default"] = {"windows": {"five_hour": {"utilization": 0.4, "resets_at": env.now + 100}}}
    run(env.mgr.poll_usage("default", force=True))
    assert env.mgr.utilization("default") == 0.4


def test_run_start_polls_when_enabled(env):
    env.sdk.behavior = finish_behavior()
    env.mgr.poll_on_start = True
    calls = []

    async def usage(seat):
        calls.append(seat.user_id)
        return {"five_hour": {"utilization": 0.1, "resets_at": env.now + 100, "status": "allowed"}}  # no reading would queue the run

    env.mgr.adapter.usage = usage
    tid = env.task()

    async def go():
        r = await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.q("SELECT 1 FROM run WHERE id = ?", r["id"]) and env.run(r["id"])["status"] != "running")

    run(go())
    assert calls == ["default"]


def test_busy_database_does_not_kill_the_event_pump(env, monkeypatch):
    """A locked database while writing an event used to end the pump; the run stayed "running" forever."""
    import sqlite3
    env.sdk.behavior = finish_behavior()
    tid = env.task()
    real, fails = env.mgr._on_event, {"n": 0}
    env.mgr.db_retry_s = 0.01

    async def flaky(live, ev):
        if fails["n"] < 3:
            fails["n"] += 1
            raise sqlite3.OperationalError("database is locked")
        await real(live, ev)
    monkeypatch.setattr(env.mgr, "_on_event", flaky)

    async def go():
        r = await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run(r["id"])["status"] != "running")

    run(go())
    assert fails["n"] == 3
    assert env.run("A-05.1")["status"] == "finished"
    assert "turn_end" in [e["kind"] for e in env.events("A-05.1")]


def test_reads_do_not_take_the_write_lock(env):
    """An INSERT OR IGNORE in a read path held the write lock for the whole request."""
    from moshpit import db
    from moshpit.flow import discovery
    conn = db.connect(env.db_path)
    try:
        p = dict(conn.execute("SELECT * FROM project WHERE id = 'demo'").fetchone())
        discovery.state(conn, p)
        conn.commit()
        discovery.state(conn, p)
        assert not conn.in_transaction
    finally:
        conn.close()


def test_newer_windows_keeps_the_reading_of_the_newest_window():
    """After a reset, a session that started earlier still reports the old window. It must not overwrite the
    fresh reading, or the meter flips between 56% and 0%."""
    from moshpit.runs.manager import newer_windows
    fresh = {"five_hour": {"utilization": 0.0, "resets_at": 2000.0, "status": "allowed"}}
    stale = {"five_hour": {"utilization": 0.56, "resets_at": 1000.0, "status": "allowed"},
             "seven_day": {"utilization": 0.37, "resets_at": 9000.0, "status": "allowed"}}
    out = newer_windows(fresh, stale)
    assert out["five_hour"]["utilization"] == 0.0 and out["seven_day"]["utilization"] == 0.37
    later = {"five_hour": {"utilization": 0.1, "resets_at": 2000.0, "status": "allowed"}}
    assert newer_windows(out, later)["five_hour"]["utilization"] == 0.1      # same window: the latest reading wins
    assert newer_windows({}, stale) == stale


def test_a_stale_run_report_after_a_reset_does_not_overwrite_the_poll(env):
    """End to end: the poll saw the new window; a run still reports the old one."""
    async def behavior(client, text):
        yield init_msg()
        yield rate_limit_msg(five=0.56, seven=0.37, resets=int(env.now) - 10)   # the window that already reset
        await client._gate.wait()
        yield result_msg()

    env.sdk.behavior = behavior
    t1 = env.task("a")
    env.mgr.seats["default"] = {"windows": {"five_hour": {"utilization": 0.0, "resets_at": env.now + 18000,
                                                          "status": "allowed"}}}

    async def go():
        await env.mgr.start_run("demo", "A-05", t1)
        await env.until(lambda: env.mgr.seats["default"].get("source") == "run")
        meter = env.mgr.meter()
        await env.mgr.stop_all()
        return meter

    meter = run(go())
    assert meter[0]["five_hour"]["utilization"] == 0.0


# transcript gaps --------------------------------------------------------------------------

def _write_transcript(root, session_id, lines):
    d = root / "-some-project"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{session_id}.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n")


def _assistant(mid, usage, *tools, sidechain=False):
    return {"type": "assistant", "isSidechain": sidechain, "message": {
        "id": mid, "usage": usage, "content": [{"type": "tool_use", "id": t, "name": n, "input": {}} for t, n in tools]}}


def test_transcript_fills_missing_usage_and_tool_calls(env):
    from tests.fakes import tool_msg

    async def behavior(client, text):
        yield init_msg()
        yield tool_msg("Read", {"file_path": "a.py"}, id="t1")
        await client._gate.wait()
        yield result_msg(subtype="error_during_execution", is_error=True, tokens=(10, 5))
    env.sdk.behavior = behavior
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run("A-05.1")["session_id"] and any(
            e["kind"] == "tool_call" for e in env.events("A-05.1")))
        u1 = {"input_tokens": 100, "output_tokens": 40, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 50}
        u2 = {"input_tokens": 50, "output_tokens": 20, "cache_read_input_tokens": 500, "cache_creation_input_tokens": 0}
        _write_transcript(env.mgr.transcripts_root, env.run("A-05.1")["session_id"], [
            _assistant("m1", u1, ("t1", "Read")), _assistant("m1", u1),  # one API message written as two lines
            _assistant("m2", u2, ("t2", "Bash")),
            _assistant("m3", {"output_tokens": 999}, ("t3", "Grep"), sidechain=True)])
        await env.mgr.stop("demo", "A-05.1")
        await env.until(lambda: env.run("A-05.1")["status"] != "running")

    run(go())
    calls = env.events("A-05.1", "tool_call")
    assert [(c["id"], c.get("source")) for c in calls] == [("t1", None), ("t2", "transcript")]
    u = env.q("SELECT tokens_in, tokens_out, tokens_cache_read, tokens_cache_write FROM usage_record"
              " WHERE run_id='A-05.1' ORDER BY rowid")
    assert sum(r["tokens_out"] for r in u) == 60 and sum(r["tokens_in"] for r in u) == 150
    assert u[-1] == {"tokens_in": 140, "tokens_out": 55, "tokens_cache_read": 1497, "tokens_cache_write": 48}


def test_transcript_adds_nothing_when_the_log_is_complete(env):
    env.sdk.behavior = finish_behavior()
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.run("A-05.1")["session_id"])
        _write_transcript(env.mgr.transcripts_root, env.run("A-05.1")["session_id"], [
            _assistant("m1", {"input_tokens": 10, "output_tokens": 5})])
        await env.until(lambda: env.run("A-05.1")["status"] != "running")

    run(go())
    assert env.q("SELECT COUNT(*) AS n FROM usage_record WHERE run_id='A-05.1'") == [{"n": 1}]
    assert not [e for e in env.events("A-05.1") if e["kind"] == "tool_call"]


def test_resumed_run_does_not_count_the_earlier_run_calls_again(env):
    """A resumed run reads a transcript that also holds the earlier run's messages."""
    from claude_agent_sdk import AssistantMessage, TextBlock

    def amsg(mid, usage):
        return AssistantMessage(content=[TextBlock(text="work")], model="haiku", usage=usage, message_id=mid)

    u1 = {"input_tokens": 100, "output_tokens": 10}
    u2 = {"input_tokens": 50, "output_tokens": 5}
    u3 = {"input_tokens": 200, "output_tokens": 20}
    u4 = {"input_tokens": 300, "output_tokens": 30}
    state = {"n": 0}

    async def behavior(client, text):
        yield init_msg()
        state["n"] += 1
        if state["n"] == 1:  # the first run: the worker sees m1 and m2
            yield amsg("m1", u1)
            yield amsg("m2", u2)
        # the resumed run: the stream lost m3 and m4, the transcript has them
        yield result_msg()

    env.sdk.behavior = behavior
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.events("A-05.1", "turn_end"))
        await env.mgr.stop("demo", "A-05.1")
        await env.until(lambda: env.run("A-05.1")["status"] != "running")
        await env.mgr.resume_run("demo", "A-05.1", "again", manual=True)
        await env.until(lambda: env.events("A-05.2", "turn_end"))
        _write_transcript(env.mgr.transcripts_root, env.run("A-05.2")["session_id"], [
            _assistant("m1", u1), _assistant("m2", u2), _assistant("m3", u3), _assistant("m4", u4)])
        await env.mgr.stop("demo", "A-05.2")
        await env.until(lambda: env.run("A-05.2")["status"] != "running")

    run(go())
    first = env.q("SELECT calls, context_sum FROM usage_record WHERE run_id='A-05.1' ORDER BY rowid")
    assert first == [{"calls": 2, "context_sum": 150}]
    # the worker row lost the calls; the transcript gap adds m3 and m4 only, not m1 and m2 again,
    # and it also subtracts the tokens of the earlier run's worker row
    second = env.q("SELECT tokens_in, tokens_out, calls, context_sum FROM usage_record"
                   " WHERE run_id='A-05.2' ORDER BY rowid")
    assert second == [{"tokens_in": 10, "tokens_out": 5, "calls": 0, "context_sum": 0},
                      {"tokens_in": 630, "tokens_out": 55, "calls": 2, "context_sum": 500}]


def test_resumed_run_chain_subtracts_every_earlier_run(env):
    """A third run on the same session subtracts the rows of runs 1 and 2, not only run 2."""
    from claude_agent_sdk import AssistantMessage, TextBlock

    def amsg(mid, usage):
        return AssistantMessage(content=[TextBlock(text="work")], model="haiku", usage=usage, message_id=mid)

    u1 = {"input_tokens": 100, "output_tokens": 10}
    u2 = {"input_tokens": 50, "output_tokens": 5}
    u3 = {"input_tokens": 200, "output_tokens": 20}
    u4 = {"input_tokens": 300, "output_tokens": 30}
    u5 = {"input_tokens": 400, "output_tokens": 40}
    u6 = {"input_tokens": 500, "output_tokens": 50}
    state = {"n": 0}

    async def behavior(client, text):
        yield init_msg()
        state["n"] += 1
        if state["n"] == 1:  # the first run: the worker sees m1 and m2
            yield amsg("m1", u1)
            yield amsg("m2", u2)
        elif state["n"] == 2:  # the second run: the worker sees m3 and m4
            yield amsg("m3", u3)
            yield amsg("m4", u4)
        # the third run: the stream lost everything, the transcript has m1..m6
        yield result_msg()

    env.sdk.behavior = behavior
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.events("A-05.1", "turn_end"))
        await env.mgr.stop("demo", "A-05.1")
        await env.until(lambda: env.run("A-05.1")["status"] != "running")
        await env.mgr.resume_run("demo", "A-05.1", "again", manual=True)
        await env.until(lambda: env.events("A-05.2", "turn_end"))
        await env.mgr.stop("demo", "A-05.2")
        await env.until(lambda: env.run("A-05.2")["status"] != "running")
        await env.mgr.resume_run("demo", "A-05.2", "again", manual=True)
        await env.until(lambda: env.events("A-05.3", "turn_end"))
        _write_transcript(env.mgr.transcripts_root, env.run("A-05.3")["session_id"], [
            _assistant("m1", u1), _assistant("m2", u2), _assistant("m3", u3),
            _assistant("m4", u4), _assistant("m5", u5), _assistant("m6", u6)])
        await env.mgr.stop("demo", "A-05.3")
        await env.until(lambda: env.run("A-05.3")["status"] != "running")

    run(go())
    # runs 1 and 2 ended before the transcript was written, so they only have their worker row
    assert env.q("SELECT tokens_in, tokens_out, calls, context_sum FROM usage_record"
                 " WHERE run_id='A-05.1' ORDER BY rowid") == [
        {"tokens_in": 10, "tokens_out": 5, "calls": 2, "context_sum": 150}]
    assert env.q("SELECT tokens_in, tokens_out, calls, context_sum FROM usage_record"
                 " WHERE run_id='A-05.2' ORDER BY rowid") == [
        {"tokens_in": 10, "tokens_out": 5, "calls": 2, "context_sum": 500}]
    # the gap of the third run subtracts the rows of runs 1 and 2 as well: calls 6-0-4, context 1550-0-650
    third = env.q("SELECT tokens_in, tokens_out, calls, context_sum FROM usage_record"
                  " WHERE run_id='A-05.3' ORDER BY rowid")
    assert third == [{"tokens_in": 10, "tokens_out": 5, "calls": 0, "context_sum": 0},
                     {"tokens_in": 1520, "tokens_out": 140, "calls": 2, "context_sum": 900}]


def test_resumed_run_that_missed_nothing_gets_no_gap_row(env):
    """The transcript of a resumed run holds every message; the earlier run's rows already cover them."""
    from claude_agent_sdk import AssistantMessage, TextBlock

    def amsg(mid, usage):
        return AssistantMessage(content=[TextBlock(text="work")], model="haiku", usage=usage, message_id=mid)

    m1 = {"input_tokens": 1, "output_tokens": 1}
    m2 = {"input_tokens": 2, "output_tokens": 2}
    m3 = {"input_tokens": 3, "output_tokens": 4}
    state = {"n": 0}

    async def behavior(client, text):
        yield init_msg()
        state["n"] += 1
        if state["n"] == 1:  # the first run: the worker sees m1 and m2
            yield amsg("m1", m1)
            yield amsg("m2", m2)
        else:  # the resumed run: the worker sees m3, nothing is lost
            yield amsg("m3", m3)
        yield result_msg()

    env.sdk.behavior = behavior
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.events("A-05.1", "turn_end"))
        await env.mgr.stop("demo", "A-05.1")
        await env.until(lambda: env.run("A-05.1")["status"] != "running")
        await env.mgr.resume_run("demo", "A-05.1", "again", manual=True)
        await env.until(lambda: env.events("A-05.2", "turn_end"))
        _write_transcript(env.mgr.transcripts_root, env.run("A-05.2")["session_id"], [
            _assistant("m1", m1), _assistant("m2", m2), _assistant("m3", m3)])
        await env.mgr.stop("demo", "A-05.2")
        await env.until(lambda: env.run("A-05.2")["status"] != "running")

    run(go())
    # tokens_out 1+2+4=7 does not exceed the worker row 5 plus the earlier run's 5, so there is no gap row
    rows = env.q("SELECT tokens_in, tokens_out, calls, context_sum FROM usage_record"
                 " WHERE run_id='A-05.2' ORDER BY rowid")
    assert rows == [{"tokens_in": 10, "tokens_out": 5, "calls": 1, "context_sum": 3}]


# messages to running agents -----------------------------------------------------------------

def start_hanging(env):
    env.sdk.behavior = hang_behavior()
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.events("A-05.1", "system"))
    return go


def test_message_during_a_turn_is_queued_and_delivered_at_turn_end_in_order(env):
    async def go():
        await start_hanging(env)()
        await env.until(lambda: env.mgr.live[("demo", "A-05.1")].turn_active)
        a = await env.mgr.send_message("demo", "A-05.1", "first")
        b = await env.mgr.send_message("demo", "A-05.1", "second")
        assert (a["id"], b["id"]) == ("m1", "m2")
        assert [m["text"] for m in env.mgr.outbox("demo", "A-05.1")] == ["first", "second"]
        assert env.client().prompts == [env.client().prompts[0]]  # nothing sent yet
        await env.mgr.interrupt("demo", "A-05.1")
        await env.until(lambda: len(env.client().prompts) == 2)
        assert env.client().prompts[1] == "first\n\nsecond"
        assert env.mgr.outbox("demo", "A-05.1") == []
        ev = [e for e in env.events("A-05.1", "system") if e["event"].startswith("message_")]
        assert [e["event"] for e in ev] == ["message_queued", "message_queued", "message_delivered"]
        assert ev[2]["ids"] == ["m1", "m2"]
        await env.mgr.stop("demo", "A-05.1")
    run(go())


def test_redirect_keeps_the_session_and_sends_the_message(env):
    async def go():
        await start_hanging(env)()
        await env.until(lambda: env.mgr.live[("demo", "A-05.1")].turn_active)
        res = await env.mgr.redirect("demo", "A-05.1", "do B instead", person=True)
        assert res == {"interrupted": True}
        await env.until(lambda: len(env.client().prompts) == 2)
        assert env.client().prompts[1] == "do B instead" and env.client().interrupted == 1
        assert not env.client().disconnected and env.run("A-05.1")["status"] == "running"
        assert len(env.sdk.clients) == 1
        await env.mgr.stop("demo", "A-05.1")
    run(go())


def test_run_that_ends_with_queued_messages_reports_them(env):
    async def go():
        await start_hanging(env)()
        await env.until(lambda: env.mgr.live[("demo", "A-05.1")].turn_active)
        await env.mgr.send_message("demo", "A-05.1", "too late")
        await env.mgr.stop("demo", "A-05.1")
        await env.until(lambda: env.run("A-05.1")["status"] != "running")
        ev = [e for e in env.events("A-05.1", "system") if e["event"] == "messages_undelivered"]
        assert ev and ev[0]["messages"] == [{"id": "m1", "text": "too late"}]
    run(go())


def test_broadcast_reaches_live_runs_of_the_project_except_skipped_agents(env):
    async def go():
        await start_hanging(env)()
        await env.until(lambda: env.mgr.live[("demo", "A-05.1")].turn_active)
        assert await env.mgr.broadcast("demo", "New decision D-1: x.", {"A-99"}) == ["A-05.1"]
        assert await env.mgr.broadcast("demo", "skipped", {"A-05"}) == []
        await env.until(lambda: [m["text"] for m in env.mgr.outbox("demo", "A-05.1")] == ["New decision D-1: x."])
        await env.mgr.stop("demo", "A-05.1")
    run(go())


def test_message_queued_during_handoff_goes_to_the_fresh_session(env):
    base = handoff_behavior()

    async def behavior(client, text):
        if text == HANDOFF_PROMPT:  # a message comes while the handoff turn runs
            await env.mgr.send_message("demo", "A-05.1", "use the new API")
        async for m in base(client, text):
            yield m

    env.sdk.behavior = behavior
    env.sdk.contexts[:] = [{"totalTokens": 800, "maxTokens": 1000, "percentage": 80.0},
                           {"totalTokens": 820, "maxTokens": 1000, "percentage": 82.0},
                           {"totalTokens": 100, "maxTokens": 400, "percentage": 25.0}]
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-05", tid)
        await env.until(lambda: env.q("SELECT 1 FROM run WHERE id='A-05.2' AND status='finished'"))

    run(go())
    assert "use the new API" in env.client(1).prompts[0]
    ev = {e["event"] for e in env.events("A-05.1", "system")}
    assert "message_carried" in ev and "messages_undelivered" not in ev


def test_failed_flush_keeps_the_queue_and_says_so(env):
    async def go():
        await start_hanging(env)()
        lv = env.mgr.live[("demo", "A-05.1")]
        await env.until(lambda: lv.turn_active)
        await env.mgr.send_message("demo", "A-05.1", "keep me")

        async def broken(live, text):
            raise RuntimeError("send failed: cannot write /srv/My Data/alex/s.jsonl")
        env.mgr._send = broken
        await env.mgr._flush_outbox(lv)
        assert [m["text"] for m in env.mgr.outbox("demo", "A-05.1")] == ["keep me"]
        assert not [e for e in env.events("A-05.1", "system") if e["event"] == "message_delivered"]
        errors = env.events("A-05.1", "error")
        assert [e["message"] for e in errors if e.get("kind") == "message_send"] == ["send failed: cannot write <path>"]
        del env.mgr._send
        await env.mgr.stop("demo", "A-05.1")
    run(go())


def test_broadcast_skips_the_asking_run(env):
    async def go():
        await start_hanging(env)()
        await env.until(lambda: env.mgr.live[("demo", "A-05.1")].turn_active)
        assert await env.mgr.broadcast("demo", "New decision D-2: y.", set(), {"A-05.1"}) == []
        await env.mgr.stop("demo", "A-05.1")
    run(go())


def test_the_flow_is_told_of_a_run_end_even_when_the_end_handling_raises(env):
    """Every end path ends with the flow's hook (it drains the start queue), also when a step before it raises."""
    class FakeFlow:
        ends = 0

        def _take_over(self, *a):  # a launch of a task run asks for it
            pass

        def builder_starts(self, *a):  # a start of a task run tells it
            pass

        def kept_note_at_launch(self, *a):  # a launch asks the flow for the kept note; this test keeps none
            return None

        def on_run_end(self):
            self.ends += 1

    flow = env.mgr.flow = FakeFlow()

    def boom(*a, **k):
        raise RuntimeError("the end handling failed")

    async def go():
        await start_hanging(env)()
        env.mgr._keep_or_report = boom
        await env.mgr.stop("demo", "A-05.1")
        await env.until(lambda: ("demo", "A-05.1") not in env.mgr.live)
        await env.until(lambda: flow.ends == 1)
    run(go())


def test_both_run_end_hooks_run_when_an_earlier_end_step_raises(env):
    """The reviewer hook and the queue hook are each guarded and each in `finally`: one raising does not skip the
    other, and neither is skipped by a step before them."""
    class FakeFlow:
        reviews, ends = 0, 0

        def _take_over(self, *a):
            pass

        def builder_starts(self, *a):
            pass

        def kept_note_at_launch(self, *a):
            return None

        def on_review_run_ended(self, pid, tid, run_id, reason):
            self.reviews += 1
            raise RuntimeError("the review hook failed")

        def on_run_end(self):
            self.ends += 1

    flow = env.mgr.flow = FakeFlow()

    def boom(*a, **k):
        raise RuntimeError("the end handling failed")

    async def go():
        await start_hanging(env)()
        live = env.mgr.live[("demo", "A-05.1")]
        live.role_id, live.task_id, live.shadow = "reviewer", "T-1", False
        env.mgr._keep_or_report = boom
        await env.mgr.stop("demo", "A-05.1")
        await env.until(lambda: flow.reviews == 1 and flow.ends == 1)
    run(go())


def test_failed_handoff_reports_the_queued_messages(env):
    async def go():
        await start_hanging(env)()
        lv = env.mgr.live[("demo", "A-05.1")]
        await env.until(lambda: lv.turn_active)
        await env.mgr.send_message("demo", "A-05.1", "lost?")

        async def no_handoff(live):
            return  # as when the "task too big" gate is denied
        env.mgr._handoff_run = no_handoff
        lv.exit_reason = "handoff"
        await env.mgr.adapter.stop(lv.handle, "handoff")
        await env.until(lambda: env.run("A-05.1")["status"] != "running")
        ev = [e for e in env.events("A-05.1", "system") if e["event"] == "messages_undelivered"]
        assert ev and ev[0]["messages"] == [{"id": "m1", "text": "lost?"}]
    run(go())
