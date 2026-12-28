import asyncio
import contextlib
import json
import os
import signal
import threading

import pytest
from pathlib import Path
from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

from moshpit.workers.base import Decision, RunSpec, Seat, SessionRef, UnknownRequest
from moshpit.workers.claude import ClaudeAdapter, SandboxUnavailable, clean_env, rate_limit_data, tool_allowed
from moshpit.worktree import WorktreeManager
from moshpit.workers import claude as claude_adapter
from tests.conftest import init_repo
from tests.fakes import (FakeSDK, init_msg, rate_limit_msg, result_msg, text_msg, tool_msg,
                         tool_result_msg)
from tests.sandbox_seam import without_bash_sandbox
from tests.test_tmpfolder import _alive
from tests.waiting import WAIT_S, until_async


# What the hook answers for a Bash call it does not deny in a read-only run: on to the permission callback.
ASK = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask"}}


def spec(tmp_path, **kw):
    base = dict(run_id="A-01.1", agent_id="A-01", workdir=str(tmp_path), prompt="go",
                system_append="be good", model="haiku", mode="build",
                allowed_tools=["Read", "Bash(pytest*)"], disallowed_tools=["Bash(rm -rf*)"],
                seat=Seat("u1", "/seat/dir"))
    base.update(kw)
    return RunSpec(**base)


async def collect(adapter, handle, until="turn_end", n=1):
    out, seen = [], 0
    async for ev in adapter.events(handle):
        out.append(ev)
        if ev.kind == until:
            seen += 1
            if seen >= n:
                break
    return out


def test_clean_env_sets_git_safe_bare_repository_next_to_existing_git_config():
    env = clean_env({})
    assert (env["GIT_CONFIG_COUNT"], env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_VALUE_0"]) == (
        "1", "safe.bareRepository", "explicit")
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    # the agent env is an allow list: a git config of the parent env is not passed on, moshpit's own entry stands alone
    env = clean_env({"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "a.b", "GIT_CONFIG_KEY_1": "c.d"})
    assert env["GIT_CONFIG_COUNT"] == "1" and env["GIT_CONFIG_KEY_0"] == "safe.bareRepository"
    assert "GIT_CONFIG_KEY_1" not in env and clean_env({"GIT_CONFIG_COUNT": "x"})["GIT_CONFIG_KEY_0"]


def test_clean_env_drops_claude_and_anthropic_keeps_seat_dir():
    base = {"PATH": "/bin", "ANTHROPIC_API_KEY": "k", "CLAUDE_CODE_OAUTH_TOKEN": "t", "CLAUDECODE": "1",
            "CLAUDE_CONFIG_DIR": "/parent", "HOME": "/h"}
    env = clean_env(base, Seat("u", "/seat"))
    assert env == {"PATH": "/bin", "HOME": "/h", "CLAUDE_CONFIG_DIR": "/seat",
                   "ENABLE_CLAUDEAI_MCP_SERVERS": "false", "GIT_CONFIG_COUNT": "1",
                   "GIT_CONFIG_KEY_0": "safe.bareRepository", "GIT_CONFIG_VALUE_0": "explicit",
                   "GIT_CONFIG_NOSYSTEM": "1", "CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR": "1"}


def test_clean_env_resets_the_bash_working_dir_and_drops_cdpath():
    env = clean_env({"CDPATH": "/etc:/", "CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR": "0", "PATH": "/bin"})
    assert env["CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR"] == "1"
    assert "CDPATH" not in env and env["PATH"] == "/bin"


def test_clean_env_never_passes_the_forge_token_to_an_agent():
    base = {"PATH": "/bin", "MOSHPIT_FORGE_ACME": "FAKE-secret", "MOSHPIT_FORGE_OTHER": "x", "MOSHPIT_EXTRA_PATH": "/o"}
    env = clean_env(base)
    assert not any(k.startswith("MOSHPIT_FORGE_") for k in env)
    assert "FAKE-secret" not in " ".join(env.values())
    assert env["PATH"] and "MOSHPIT_EXTRA_PATH" not in env  # built from an allow list, not from a deny list


def test_tool_allowed_patterns():
    pats = ["Read", "Bash(pytest*)", "Edit"]
    assert tool_allowed(pats, "Read", {})
    assert tool_allowed(pats, "Bash", {"command": "pytest -q"})
    assert not tool_allowed(pats, "Bash", {"command": "git push"})
    assert not tool_allowed(pats, "Write", {})


def test_options_are_isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok")
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        h = await a.start(spec(tmp_path, moshpit_server={"type": "sdk", "name": "moshpit"},
                               mcp_servers={"docs": {"command": "x"}}))
        await collect(a, h)
        await a.stop(h)
        return h

    h = asyncio.run(go())
    c = sdk.clients[0]
    o = c.options
    assert o.strict_mcp_config is True and o.setting_sources == []
    assert set(o.mcp_servers) == {"moshpit", "docs"}
    assert o.env["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false" and o.env["CLAUDE_CONFIG_DIR"] == "/seat/dir"
    assert o.session_id == h.session_id and o.resume is None
    assert o.permission_mode == "default" and o.cwd == str(tmp_path)
    assert o.system_prompt["append"] == "be good"
    assert "mcp__moshpit__status" in o.allowed_tools and "Read" not in o.allowed_tools  # held to the workdir
    assert o.sandbox["enabled"] is True and o.sandbox["autoAllowBashIfSandboxed"] is False
    assert o.sandbox["allowUnsandboxedCommands"] is False and o.sandbox["failIfUnavailable"] is True
    assert o.hooks["PreToolUse"]
    # the CLI is started by the env -i wrapper with an allow list: the secret names are not on it, and our own
    # environment was never changed
    keep = set(o.env["MOSHPIT_CHILD_KEEP"].split())
    assert "ANTHROPIC_API_KEY" not in keep and "CLAUDE_CODE_OAUTH_TOKEN" not in keep and "CLAUDE_CONFIG_DIR" in keep
    assert o.cli_path.endswith("cli_env.sh") and o.env["MOSHPIT_CHILD_CLI"] == "/FAKE/claude"
    assert c.env_at_connect["CLAUDE_CONFIG_DIR"] == "/seat/dir"
    assert os.environ["ANTHROPIC_API_KEY"] == "secret"


def test_plan_mode_and_resume_options(tmp_path):
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        h = await a.resume(SessionRef("sess-9", str(tmp_path)), spec(tmp_path, mode="plan", prompt=""))
        await a.stop(h)

    asyncio.run(go())
    o = sdk.clients[0].options
    assert o.permission_mode == "default" and o.resume == "sess-9" and o.session_id is None
    assert {"Write", "Edit", "ExitPlanMode", "EnterPlanMode"} <= set(o.disallowed_tools)  # read-only role
    assert sdk.clients[0].prompts == []


def test_events_in_order_and_cost_delta(tmp_path):
    async def behavior(client, text):
        yield init_msg()
        yield text_msg("hi")
        yield tool_msg("Read", {"file_path": "a"})
        yield tool_result_msg(content="file text")
        yield rate_limit_msg(five=0.4, seven=0.5)
        yield result_msg(cost=0.30 if text == "go" else 0.45, tokens=(7, 3))

    sdk = FakeSDK(behavior, contexts=[{"totalTokens": 20000, "maxTokens": 100000, "percentage": 20.0}])
    a = ClaudeAdapter(sdk)

    async def go():
        h = await a.start(spec(tmp_path, cost_baseline_usd=0.1))
        first = await collect(a, h)
        await a.send(h, "more")
        second = await collect(a, h)
        await a.stop(h)
        return first, second

    first, second = asyncio.run(go())
    kinds = [e.kind for e in first]
    assert kinds == ["started", "assistant_text", "tool_call", "tool_result", "rate_limit", "usage", "turn_end"]
    assert [e.seq for e in first] == list(range(1, 8))
    assert first[0].data["version"] == "claude 2.1.337"
    rl = first[4].data
    assert rl["utilization"] == 0.5 and rl["windows"]["five_hour"]["utilization"] == 0.4
    u = first[5].data
    assert u["tokens_in"] == 7 and u["cache_read"] == 3 and u["cache_write"] == 2
    assert u["cost_estimate"] == pytest.approx(0.2)  # 0.30 minus baseline 0.1
    assert second[-2].data["cost_estimate"] == pytest.approx(0.15)  # 0.45 minus 0.30
    assert first[-1].data["context"]["fraction"] == pytest.approx(0.2)
    assert first[-1].data["subtype"] == "success"
    assert second[-1].seq == first[-1].seq + len(second)


def test_rate_limit_rejected_data():
    d = rate_limit_data(rate_limit_msg(status="rejected", window_status={"five_hour": "rejected"},
                                       resets=1234).rate_limit_info)
    assert d["status"] == "rejected" and d["resets_at"] == 1234
    d = rate_limit_data(rate_limit_msg(window_status={"seven_day": "rejected"}, resets=1000).rate_limit_info)
    assert d["status"] == "rejected" and d["resets_at"] == 2000  # the seven_day window


def test_permission_request_waits_for_answer(tmp_path):
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        h = await a.start(spec(tmp_path))
        await collect(a, h)
        client = sdk.clients[0]
        # allow list: no event, allowed at once
        r_allow = await client.call_tool_gate("Bash", {"command": "pytest -q"})
        # not in allow list: waits
        task = asyncio.create_task(client.call_tool_gate("Bash", {"command": "git push"}))
        ev = await asyncio.wait_for(a.events(h).__anext__(), 30)
        assert not task.done()
        await a.answer(h, ev.data["request_id"], Decision(False, "no pushing"))
        r_deny = await task
        with pytest.raises(UnknownRequest):
            await a.answer(h, ev.data["request_id"], Decision(True))
        await a.stop(h)
        return ev, r_allow, r_deny

    ev, r_allow, r_deny = asyncio.run(go())
    assert ev.kind == "permission_request" and ev.data["tool"] == "Bash"
    assert isinstance(r_allow, PermissionResultAllow)
    assert isinstance(r_deny, PermissionResultDeny) and r_deny.message == "no pushing"


@pytest.mark.parametrize("allowed", [[], ["Read", "Write", "Edit(*.py)"]])
def test_the_callback_allows_no_edit_and_asks_nobody(tmp_path, allowed):
    """The CLI allows edits inside the worktree by its own rule. A call that reaches moshpit is refused, also one a
    person could have approved before: a question would put no event before the answer."""
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        h = await a.start(spec(tmp_path, allowed_tools=allowed))
        await collect(a, h)
        c = sdk.clients[0]
        out = [await asyncio.wait_for(c.call_tool_gate(tool, {"file_path": path}), 10)
               for tool in ("Write", "Edit") for path in ("/etc/passwd", str(tmp_path / "x.py"))]
        await a.stop(h)
        return c.options, out

    o, out = asyncio.run(go())
    assert not any(t.split("(")[0] in ("Read", "Write", "Edit") for t in o.allowed_tools)
    assert all(isinstance(r, PermissionResultDeny) for r in out)


def test_a_person_can_allow_a_tool_for_the_rest_of_the_run(tmp_path):
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        h = await a.start(spec(tmp_path, allowed_tools=[]))
        await collect(a, h)
        c = sdk.clients[0]
        t = asyncio.create_task(c.call_tool_gate("Bash", {"command": "make"}))
        ev = await a.events(h).__anext__()
        await a.answer(h, ev.data["request_id"], Decision(True, remember=True))
        first = await t
        second = await c.call_tool_gate("Bash", {"command": "make all"})  # remembered
        await a.stop(h)
        return first, second

    first, second = asyncio.run(go())
    assert isinstance(first, PermissionResultAllow) and isinstance(second, PermissionResultAllow)


@pytest.mark.parametrize("role", [{"mode": "plan"}, {"main_checkout": True}, {"allowed_tools": ["Read", "Bash"]},
                                  {"allowed_tools": ["Edit(docs/**)"]}])
def test_a_run_that_may_not_edit_gets_no_edit_rule(tmp_path, role):
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        h = await a.start(spec(tmp_path, **{"allowed_tools": ["Read", "Edit", "Write"], **role}))
        await a.stop(h)

    asyncio.run(go())
    allow = json.loads(sdk.clients[0].options.settings or "{}").get("permissions", {}).get("allow", [])
    assert not [rule for rule in allow if rule.startswith("Edit(")]


def test_ask_user_question_and_exit_plan_mode(tmp_path):
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)
    q = {"questions": [{"question": "pytest or unittest?", "multiSelect": False,
                        "options": [{"label": "pytest"}, {"label": "unittest"}]}]}

    async def go():
        h = await a.start(spec(tmp_path, mode="plan"))
        await collect(a, h)
        c = sdk.clients[0]
        t = asyncio.create_task(c.call_tool_gate("AskUserQuestion", q))
        qev = await a.events(h).__anext__()
        await a.answer(h, qev.data["request_id"],
                       Decision(True, updated_input={"answers": {"pytest or unittest?": "pytest"}}))
        res = await t
        t2 = asyncio.create_task(c.call_tool_gate("ExitPlanMode", {"plan": "1. do it"}))
        pev = await a.events(h).__anext__()
        await a.answer(h, pev.data["request_id"], Decision(False, "needs tests"))
        rej = await t2
        await a.stop(h)
        return qev, res, pev, rej

    qev, res, pev, rej = asyncio.run(go())
    assert qev.kind == "question"
    assert qev.data["questions"] == [{"text": "pytest or unittest?", "multi": False,
                                      "options": ["pytest", "unittest"]}]
    assert res.updated_input["answers"] == {"pytest or unittest?": "pytest"}
    assert res.updated_input["questions"] == q["questions"]
    assert pev.kind == "permission_request" and pev.data["tool"] == "ExitPlanMode"
    assert pev.data["input"]["plan"] == "1. do it"
    assert isinstance(rej, PermissionResultDeny) and rej.message == "needs tests"


def test_interrupt_and_stop(tmp_path):
    async def behavior(client, text):
        yield init_msg()
        await client._gate.wait()
        yield result_msg(subtype="error_during_execution", is_error=True)

    sdk = FakeSDK(behavior)
    a = ClaudeAdapter(sdk)

    async def go():
        h = await a.start(spec(tmp_path))
        await asyncio.sleep(0.05)
        await a.interrupt(h)
        evs = await collect(a, h)
        await a.stop(h)
        rest = [e async for e in a.events(h)]
        return evs, rest

    evs, rest = asyncio.run(go())
    assert evs[-1].kind == "turn_end" and evs[-1].data["subtype"] == "error_during_execution"
    assert sdk.clients[0].interrupted == 1 and sdk.clients[0].disconnected
    assert [e.kind for e in rest] == ["finished"] and rest[0].data["exit_reason"] == "stopped"


def test_stop_during_turn_interrupts_first(tmp_path):
    async def behavior(client, text):
        yield init_msg()
        await client._gate.wait()
        yield result_msg(subtype="error_during_execution", is_error=True)

    sdk = FakeSDK(behavior)
    a = ClaudeAdapter(sdk)

    async def go():
        h = await a.start(spec(tmp_path))
        await asyncio.sleep(0.05)
        await a.stop(h, "completed")
        return [e async for e in a.events(h)]

    evs = asyncio.run(go())
    assert sdk.clients[0].interrupted == 1
    assert evs[-1].kind == "finished" and evs[-1].data["exit_reason"] == "completed"


def test_crash_emits_error_and_finished(tmp_path):
    async def behavior(client, text):
        yield init_msg()
        raise RuntimeError("boom")

    a = ClaudeAdapter(FakeSDK(behavior))

    async def go():
        h = await a.start(spec(tmp_path))
        return [e async for e in a.events(h)]

    evs = asyncio.run(go())
    assert [e.kind for e in evs][-2:] == ["error", "finished"]
    assert evs[-2].data["kind"] == "crashed" and evs[-1].data["exit_reason"] == "crashed"


def test_the_crashed_event_carries_the_error_type_but_no_path_or_token(tmp_path):
    async def behavior(client, text):
        yield init_msg()
        raise RuntimeError("cannot open /tmp/zz/secret.txt Bearer AbCdEfGhIjKlMnOpQrStUvWxYz0123456789 "
                           "sk-ant-FAKEabcdefghijklmnop")

    a = ClaudeAdapter(FakeSDK(behavior))

    async def go():
        h = await a.start(spec(tmp_path))
        return [e async for e in a.events(h)]

    (crash,) = [e for e in asyncio.run(go()) if e.kind == "error"]
    message = crash.data["message"]
    assert crash.data["kind"] == "crashed" and "RuntimeError" in message
    for secret in ("/tmp/zz", "secret.txt", "AbCdEfGhIjKl", "sk-ant", "FAKEabc"):
        assert secret not in message, (secret, message)


def test_one_process_per_session(tmp_path):
    a = ClaudeAdapter(FakeSDK())

    async def go():
        h = await a.start(spec(tmp_path))
        with pytest.raises(RuntimeError):
            await a.resume(SessionRef(h.session_id, str(tmp_path)), spec(tmp_path, run_id="A-01.2"))
        await a.stop(h)

    asyncio.run(go())


def test_ask_user_question_answer_becomes_answers_map():
    from moshpit.workers.claude import _with_answers

    q = {"questions": [{"question": "Which test tool?", "options": [{"label": "pytest"}]}]}
    out = _with_answers(q, {**q, "answer": "pytest"})
    assert out["answers"] == {"Which test tool?": "pytest"} and "answer" not in out
    two = {"questions": [{"question": "A?"}, {"question": "B?"}]}
    out = _with_answers(two, {**two, "answer": {"A?": "x", "B?": "y"}})
    assert out["answers"] == {"A?": "x", "B?": "y"}


@pytest.mark.parametrize("allowed", [["Read", "Grep", "Glob", "LS", "NotebookRead"], []])
@pytest.mark.parametrize("tool", ["Read", "Grep", "Glob", "LS", "NotebookRead"])
def test_a_read_that_the_cli_asks_about_is_refused_in_one_plain_line(tmp_path, tool, allowed):
    """No person is asked, also when the role does not list the tool. The text names no folder of this machine."""
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        h = await a.start(spec(tmp_path, allowed_tools=allowed))
        await collect(a, h)
        answer = await asyncio.wait_for(sdk.clients[0].call_tool_gate(tool, {"path": "/elsewhere"}), 30)
        await a.stop(h)
        return answer

    answer = asyncio.run(go())
    assert isinstance(answer, PermissionResultDeny)
    assert answer.message == "You may read only files in your project folder and your own temporary folder."


def test_the_run_may_read_its_own_temporary_folder_and_no_rule_is_added_without_one(tmp_path, monkeypatch):
    without_bash_sandbox(monkeypatch)

    def permissions(**kw):
        sdk = FakeSDK()
        a = ClaudeAdapter(sdk)

        async def go():
            await a.stop(await a.start(spec(tmp_path, **kw)))
        asyncio.run(go())
        settings = sdk.clients[0].options.settings
        return json.loads(settings).get("permissions")

    assert permissions(scratch="/s/run-1", deny_read=("/x",)) == {
        "allow": ["Read(//s/run-1/**)"], "deny": ["Read(//x)", "Read(//x/**)"]}
    assert permissions(scratch="/s/run-1") == {"allow": ["Read(//s/run-1/**)"]}
    assert permissions(deny_read=("/x",)) == {"deny": ["Read(//x)", "Read(//x/**)"]}
    assert permissions() is None


def test_read_tools_stay_in_the_workdir_and_bash_is_sandboxed(tmp_path, monkeypatch):
    """The CLI allows reads in the workdir itself (tests/test_read_confinement.py), so the callback refuses the rest;
    the CLI also gets Read deny rules for moshpit and other projects, which hold for sandboxed Bash too."""
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)
    other = "/home/someone/projects/tool-source"

    async def go():
        h = await a.start(spec(tmp_path, allowed_tools=["Read", "Grep", "Glob", "Bash(pytest*)"], deny_read=(other,)))
        await collect(a, h)
        c = sdk.clients[0]
        out = {}
        for name, tool, inp in [
                ("read_out", "Read", {"file_path": other + "/README.md"}),
                ("read_up", "Read", {"file_path": "../../x"}),
                ("read_home", "Read", {"file_path": "~/.ssh/id_rsa"}),
                ("grep_out", "Grep", {"pattern": "x", "path": "/home"}),
                ("glob_out", "Glob", {"pattern": "/home/**/*.py"}),
                ("glob_up", "Glob", {"pattern": "../**/*.md"})]:
            out[name] = await c.call_tool_gate(tool, inp)
        await a.stop(h)
        return c.options, out

    o, out = asyncio.run(go())
    for k in ("read_out", "read_up", "read_home", "grep_out", "glob_out", "glob_up"):
        assert isinstance(out[k], PermissionResultDeny), k
    assert not {"Read", "Grep", "Glob"} & set(o.allowed_tools)
    assert json.loads(o.settings)["permissions"]["deny"] == [f"Read(/{other})", f"Read(/{other}/**)"]  # the path does not exist: both forms
    hook = o.hooks["PreToolUse"][0].hooks[0]

    def bash(cmd):
        return asyncio.run(hook({"tool_name": "Bash", "tool_input": {"command": cmd}}, "t1", None))

    assert bash(f"pytest -q; cat {other}/README.md")["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert bash("pytest -q tests/") == {"continue_": True}
    # no fetch or pull, anywhere in a chain; the reason says to merge the local main
    for cmd in ("git fetch origin", "cd sub && git fetch", "git -C . pull --rebase", "git remote add up x"):
        out = bash(cmd)["hookSpecificOutput"]
        assert out["permissionDecision"] == "deny" and "merge main into your branch" in out["permissionDecisionReason"], cmd
    assert bash("git rebase main") == {"continue_": True}
    from moshpit.workers.claude import bash_reads_denied
    data = str(Path.home() / ".moshpit")
    from moshpit.workers.claude import OUTSIDE_DENY
    assert bash_reads_denied("cat ~/.moshpit/moshpit.db", (data,)) == OUTSIDE_DENY
    assert bash_reads_denied("ls $HOME/.moshpit", (data,)) == OUTSIDE_DENY
    assert bash_reads_denied("ls ~/work", (data,)) is None


def test_no_run_starts_when_the_bash_sandbox_cannot_run(tmp_path, monkeypatch):
    """The CLI would quietly run Bash without the sandbox (seen live with socat missing): fail closed."""
    from moshpit.workers import claude as cl
    monkeypatch.setattr(cl, "sandbox_missing", lambda: ["socat"])
    a = ClaudeAdapter(FakeSDK())
    with pytest.raises(cl.SandboxUnavailable, match="socat"):
        asyncio.run(a.start(spec(tmp_path, allowed_tools=["Bash(pytest*)"])))


def test_extra_path_goes_in_front_of_path(monkeypatch):
    from moshpit.workers.claude import clean_env
    monkeypatch.setenv("MOSHPIT_EXTRA_PATH", "/opt/tools/bin")
    assert clean_env({"PATH": "/usr/bin"})["PATH"] == "/opt/tools/bin:/usr/bin"
    monkeypatch.delenv("MOSHPIT_EXTRA_PATH")
    assert "PATH" not in clean_env({})


def test_sandbox_hosts_come_from_the_project(monkeypatch):
    """D-29: a project can give agent Bash no network at all; None keeps the moshpit default hosts."""
    from moshpit.workers import claude as cl
    monkeypatch.setattr(cl, "sandbox_missing", lambda: [])
    assert cl.sandbox_settings(())[0]["network"]["allowedDomains"] == cl.SANDBOX_DOMAINS
    assert cl.sandbox_settings((), ())[0]["network"]["allowedDomains"] == []
    assert cl.sandbox_settings((), ("pypi.org",))[0]["network"]["allowedDomains"] == ["pypi.org"]


def test_main_checkout_runs_only_read(tmp_path):
    """A run in the main checkout (no task worktree) may read with Bash but not write, and has no edit tools."""
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        h = await a.start(spec(tmp_path, main_checkout=True, allowed_tools=["Read", "Bash", "Bash(pytest*)", "Write"]))
        await collect(a, h)
        c = sdk.clients[0]
        out = {cmd: await c.call_tool_gate("Bash", {"command": cmd})
               for cmd in ("git status", "cat brief.md", "python3 - <<'E'\nopen('x','w')\nE", "pytest -q")}
        out["Write"] = await c.call_tool_gate("Write", {"file_path": str(tmp_path / "x.md")})
        await a.stop(h)
        return c.options, out

    o, out = asyncio.run(go())
    assert not any(t.startswith("Bash") for t in o.allowed_tools)
    assert isinstance(out["git status"], PermissionResultAllow) and isinstance(out["cat brief.md"], PermissionResultAllow)
    for k in ("python3 - <<'E'\nopen('x','w')\nE", "pytest -q", "Write"):
        assert isinstance(out[k], PermissionResultDeny) and "main checkout" in out[k].message


@pytest.mark.parametrize("main,there,closed", [
    (True, (".git", ".moshpit"), (".git", ".moshpit")), (True, (), ()), (False, (".git", ".moshpit"), ())])
def test_only_a_main_checkout_run_has_its_own_folders_closed(tmp_path, main, there, closed):
    """A missing folder gets no rule: the CLI would put a stand-in file there."""
    for name in there:
        (tmp_path / name).mkdir()
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        await a.stop(await a.start(spec(tmp_path, workdir=str(link), main_checkout=main)))

    link = tmp_path / "link"  # a project reached through a link: the rule names the real folder
    link.symlink_to(tmp_path)
    asyncio.run(go())
    denied = sdk.clients[0].options.sandbox["filesystem"].get("denyWrite", [])
    assert denied == [str(tmp_path.resolve() / name) for name in (*closed, *((".worktrees",) if main else ()))]


def test_a_main_checkout_run_closes_the_top_folder_of_the_task_folders_and_makes_it(tmp_path):
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        await a.stop(await a.start(spec(tmp_path, main_checkout=True, task_root="build")))

    asyncio.run(go())
    denied = sdk.clients[0].options.sandbox["filesystem"]["denyWrite"]
    assert denied == [str(tmp_path.resolve() / name) for name in (".worktrees", "build")]
    assert (tmp_path / ".worktrees").is_dir() and (tmp_path / "build").is_dir()


def test_a_main_checkout_run_is_refused_when_the_task_folders_cannot_be_made(tmp_path):
    (tmp_path / "build").write_text("x")

    with pytest.raises(SandboxUnavailable, match="cannot be made"):
        asyncio.run(ClaudeAdapter(FakeSDK()).start(spec(tmp_path, main_checkout=True, task_root="build")))


@pytest.mark.parametrize("name", [".git", ".moshpit", ".worktrees"])
def test_a_main_checkout_run_is_refused_when_its_own_folder_is_a_link(tmp_path, name):
    (tmp_path / "real").mkdir()
    (tmp_path / name).symlink_to(tmp_path / "real")

    with pytest.raises(SandboxUnavailable, match=f"`{name}` in the project folder is a link"):
        asyncio.run(ClaudeAdapter(FakeSDK()).start(spec(tmp_path, main_checkout=True)))


@pytest.mark.parametrize("with_lfs", [False, True])
def test_a_task_run_with_its_own_git_folder_borrows_only_the_projects_objects(tmp_path, with_lfs):
    repo = init_repo(tmp_path / "repo")
    if with_lfs:
        (repo / ".git" / "lfs" / "objects").mkdir(parents=True)
    folder = WorktreeManager(repo).create_own("T-1").path
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        await a.stop(await a.start(spec(tmp_path, workdir=str(folder), repo=str(repo))))

    asyncio.run(go())
    files = sdk.clients[0].options.sandbox["filesystem"]
    assert str(repo / ".git" / "objects") in files["allowRead"] and str(repo / ".git") not in files["allowRead"]
    assert (str(repo / ".git" / "lfs" / "objects") in files["allowRead"]) is with_lfs
    assert files["denyWrite"] == [str(repo / ".git"), *(str(folder / ".git" / name)
                                                        for name in ("config", "objects/info/alternates"))]  # no `hooks`: missing


@pytest.mark.parametrize("linked", ["objects", "lfs/objects"])
def test_a_task_run_is_refused_when_what_it_borrows_is_a_link(tmp_path, linked):
    repo = init_repo(tmp_path / "repo")
    folder = WorktreeManager(repo).create_own("T-1").path
    (repo / ".git" / "lfs" / "objects").mkdir(parents=True)
    (repo / ".git" / linked).rename(tmp_path / "elsewhere")
    (repo / ".git" / linked).symlink_to(tmp_path / "elsewhere")

    with pytest.raises(SandboxUnavailable, match="reached through a link"):
        asyncio.run(ClaudeAdapter(FakeSDK()).start(spec(tmp_path, workdir=str(folder), repo=str(repo))))


@pytest.mark.parametrize("cmd,hit", [
    ("git fetch origin", True), ("cd wt && git fetch", True), ("git -C . pull --rebase", True),
    ("git -c a=b fetch", True), ("git remote add up x", True), ("git remote set-url origin x", True),
    ("git ls-remote origin", True), ("git  fetch", True), ("/usr/bin/git fetch", True), ("env X=1 git fetch", True),
    ("sh -c 'git pull'", True), ("git --git-dir=x fetch", True), ("git --no-pager fetch", True),
    ('git -C "a b" fetch', True), ("git remote update", True), ("git submodule update --remote", True),
    ("git clone https://example.org/x.git", True), ("pytest -q\ngit pull", True),
    ("git rebase main", False), ("git log --oneline", False), ("echo fetch the data", False),
    ("git remote -v", False), ("git merge main", False), ('git commit -m "fix git fetch bug"', False),
    ('grep "git pull" README.md', False), ("git clone ../local-copy x", False), ("git submodule update", False),
])
def test_bash_uses_remote(cmd, hit):
    from moshpit.workers.claude import bash_uses_remote
    assert bash_uses_remote(cmd) is hit


def test_merge_check_send_back_says_merge_the_local_main():
    from moshpit.flow.service import merge_check_message
    for reason in ("conflict", "tests_fail"):
        text = merge_check_message({"reason": reason, "files": ["a.py"]}, "main")
        assert "git merge main" in text and "never fetch or pull" in text


CD_FORMS = ["cd ..", "cd a", "pushd a", "popd", "chdir a", "git diff && cd a", "git diff | cd a", "ls\ncd a",
            "git diff && eval c''d a", "git diff && builtin cd a", "git diff && $(echo cd) a", "(cd a)",
            "git diff; \"cd\" a", "git diff && c\\d a", "git diff && { cd a; }", "git diff && command cd a",
            "${X:-cd} a", "c{d,} a", "$'\\x63d' a", "$'\\143d' a", "`echo c`d a", "$(echo c)d a", "c${X}d a",
            "X=c; ${X}d a", "git diff && ${X:-cd} a", "git diff && c{d,} a",
            "c? ..", "[c]d ..", "eval c? ..", "builtin c?", "c(d|x) ..", ". <(printf 'c%s ..' d)",
            "source <(echo rehto/.. dc | rev)", "printf 'c%s ..' d | . /dev/stdin", "git diff && c* ..", "ls *.py",
            "trap 'c? ..' DEBUG", "trap 'eval c?' EXIT", "bash -c 'c? ..'", "sh -c '. /dev/stdin'",
            "env bash -c 'c? ..'", "command bash -c '[c]d ..'", "find . -exec sh -c '[c]d ..' ';'",
            "trap \"so'u'rce <(printf 'c%s ..' d)\" DEBUG", "bash -c \"e'v'al x\"", "trap : DEBUG",
            "t'r'ap 'x' EXIT", "\"trap\" x EXIT", "ev\\al x"]


def _plan_hook(tmp_path, allowed):
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        h = await a.start(spec(tmp_path, mode="plan", allowed_tools=allowed))
        await collect(a, h)
        return h, sdk.clients[0]

    h, c = asyncio.run(go())
    return a, h, c, c.options.hooks["PreToolUse"][0].hooks[0]


@pytest.mark.parametrize("cmd", CD_FORMS)
def test_read_only_role_hook_denies_every_cd_form(tmp_path, cmd):
    a, h, c, hook = _plan_hook(tmp_path, ["Read", "Bash(git diff*)"])
    out = asyncio.run(hook({"tool_name": "Bash", "tool_input": {"command": cmd}}, "t1", None))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny", cmd


def test_read_only_role_hook_lets_other_commands_and_build_roles_through(tmp_path):
    a, h, c, hook = _plan_hook(tmp_path, ["Read", "Bash(git diff*)"])
    for cmd in ("git diff", "cat x | head", "cat abcd pushdown cdrom", "ls a/cd", "grep -rn cd src", "grep cd f | wc -l",
                "grep 'a b' f", "git log -S 'foo' --oneline"):
        assert asyncio.run(hook({"tool_name": "Bash", "tool_input": {"command": cmd}}, "t1", None)) == ASK, cmd
    sdk = FakeSDK()
    ad = ClaudeAdapter(sdk)

    async def go():
        hh = await ad.start(spec(tmp_path, mode="build"))
        await collect(ad, hh)
        return sdk.clients[0].options.hooks["PreToolUse"][0].hooks[0]

    bhook = asyncio.run(go())
    assert asyncio.run(bhook({"tool_name": "Bash", "tool_input": {"command": "cd sub && pytest"}}, "t", None)) == {
        "continue_": True}


def test_after_a_cd_attempt_reads_stay_in_the_root_and_run_with_the_prefix(tmp_path):
    import shlex
    root = tmp_path / "wt"
    (root / "a").mkdir(parents=True)
    (root / "x").write_text("ROOT\n")
    (tmp_path / "out.txt").write_text("OUT\n")
    (root / "a" / "x").symlink_to("../../out.txt")
    a, h, c, hook = _plan_hook(root, ["Read", "Bash(git diff*)"])

    async def go():
        out = {"hook": await hook({"tool_name": "Bash", "tool_input": {"command": "cd .."}}, "t1", None)}
        for k, cmd in (("cd", "cd .."), ("up", "cat ../x")):
            t = asyncio.create_task(c.call_tool_gate("Bash", {"command": cmd}))
            await asyncio.sleep(0.05)
            out[k] = t.done()  # a call that waits for a human is not accepted
            t.cancel()
        out["x"] = await c.call_tool_gate("Bash", {"command": "cat x | head -1 && ls"})
        return out

    out = asyncio.run(go())
    assert out["hook"]["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert out["cd"] is False and out["up"] is False
    assert isinstance(out["x"], PermissionResultAllow)
    prefix = f"builtin cd -- {shlex.quote(os.path.realpath(root))} || exit 1\n"
    prefix += "[[ ${MOSHPIT_CLEAN_SHELL-} == 1 ]] || builtin exit 1\n"  # read-only: only in the clean shell
    updated = out["x"].updated_input["command"]
    assert updated == prefix + "cat x | head -1 && ls"
    import subprocess
    run = subprocess.run(["bash", "-c", "cd a\n" + prefix + "cat x"], cwd=root, capture_output=True, text=True,
                         env={"MOSHPIT_CLEAN_SHELL": "1", "PATH": os.environ["PATH"]})
    assert run.stdout == "ROOT\n"
    run = subprocess.run(["bash", "-c", "cd a && cat x"], cwd=root, capture_output=True, text=True)
    assert run.stdout == "OUT\n"  # the same command without the prefix reads outside: this is what the prefix stops


@pytest.mark.parametrize("cmd", ["true & cat x", "false || cat x", "a; cat x", "a & cat x", "false; false || cat x"])
def test_the_prefix_covers_every_part_of_a_compound_command(tmp_path, cmd):
    import subprocess
    from moshpit.workers.claude import in_root
    root, other = tmp_path / "wt", tmp_path / "other"
    root.mkdir()
    other.mkdir()
    (root / "x").write_text("ROOT\n")
    (other / "x").write_text("WRONG\n")
    full = in_root({"command": cmd}, str(root))["command"]
    run = subprocess.run(["bash", "-c", full], cwd=other, capture_output=True, text=True)
    assert "WRONG" not in run.stdout and "ROOT" in run.stdout, cmd


def test_the_prefix_exits_without_running_anything_when_the_workdir_is_gone(tmp_path):
    import subprocess
    from moshpit.workers.claude import in_root
    other = tmp_path / "other"
    other.mkdir()
    (other / "x").write_text("WRONG\n")
    for cmd in ("cat x", "false || cat x", "true & cat x", "a; cat x"):
        full = in_root({"command": cmd}, str(tmp_path / "gone"))["command"]
        run = subprocess.run(["bash", "-c", full], cwd=other, capture_output=True, text=True)
        assert run.returncode != 0 and run.stdout == "", cmd


def test_a_plan_mode_call_the_guard_rejects_but_the_allow_list_matches_runs_with_the_prefix(tmp_path):
    from moshpit.workers.readonly import read_only_bash
    cmd = "uv run pytest -q"
    assert not read_only_bash(cmd, str(tmp_path))
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        h = await a.start(spec(tmp_path, mode="plan", allowed_tools=["Read", "Bash(uv run*)"]))
        await collect(a, h)
        return await sdk.clients[0].call_tool_gate("Bash", {"command": cmd})

    r = asyncio.run(go())
    assert isinstance(r, PermissionResultAllow)
    assert r.updated_input["command"].startswith("builtin cd -- ") and r.updated_input["command"].endswith(" builtin exit 1\n" + cmd)


def test_plan_mode_leaves_no_bash_pattern_in_allowed_tools_so_the_callback_adds_the_prefix(tmp_path):
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        h = await a.start(spec(tmp_path, mode="plan", allowed_tools=["Read", "Bash(git diff*)", "Bash(pytest*)", "Bash"]))
        await collect(a, h)
        c = sdk.clients[0]
        return c.options, await c.call_tool_gate("Bash", {"command": "git diff"}), \
            await c.call_tool_gate("Bash", {"command": "pytest -q --lf"})

    o, diff, py = asyncio.run(go())
    assert not any(t.split("(")[0] == "Bash" for t in o.allowed_tools)
    assert diff.updated_input["command"].endswith("\ngit diff")
    assert py.updated_input["command"].startswith("builtin cd -- ") and py.updated_input["command"].endswith("\npytest -q --lf")


def test_a_command_a_human_approves_once_in_a_read_only_role_runs_with_the_prefix(tmp_path):
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        h = await a.start(spec(tmp_path, mode="plan", allowed_tools=["Read"]))
        await collect(a, h)
        task = asyncio.create_task(sdk.clients[0].call_tool_gate("Bash", {"command": "git -C dir log"}))
        ev = await asyncio.wait_for(a.events(h).__anext__(), 30)
        await a.answer(h, ev.data["request_id"], Decision(True, updated_input={"command": "git -C dir show"}))
        edited = await task
        task = asyncio.create_task(sdk.clients[0].call_tool_gate("Bash", {"command": "git -C dir log"}))
        ev = await asyncio.wait_for(a.events(h).__anext__(), 30)
        await a.answer(h, ev.data["request_id"], Decision(True))
        return edited, await task

    edited, plain = asyncio.run(go())
    assert edited.updated_input["command"].startswith("builtin cd -- ")
    assert edited.updated_input["command"].endswith(" builtin exit 1\ngit -C dir show")
    assert plain.updated_input["command"].startswith("builtin cd -- ") and plain.updated_input["command"].endswith("\ngit -C dir log")


def test_a_build_role_approved_command_gets_no_prefix(tmp_path):
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        h = await a.start(spec(tmp_path, mode="build"))
        await collect(a, h)
        task = asyncio.create_task(sdk.clients[0].call_tool_gate("Bash", {"command": "git push"}))
        ev = await asyncio.wait_for(a.events(h).__anext__(), 30)
        await a.answer(h, ev.data["request_id"], Decision(True))
        return await task

    assert asyncio.run(go()).updated_input is None


@pytest.mark.parametrize("mode,main,expected", [("plan", False, "1"), ("build", True, "1"), ("build", False, "0")])
def test_read_only_roles_pin_the_bash_working_dir_env_even_when_the_spec_sets_it(tmp_path, mode, main, expected):
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        await collect(a, await a.start(spec(tmp_path, mode=mode, main_checkout=main,
                                            env={"CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR": "0"})))
        return sdk.clients[0].options.env

    assert asyncio.run(go())["CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR"] == expected


def test_build_roles_keep_their_bash_patterns_in_allowed_tools(tmp_path):
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        await collect(a, await a.start(spec(tmp_path, mode="build")))
        return sdk.clients[0].options

    assert "Bash(pytest*)" in asyncio.run(go()).allowed_tools


def test_main_checkout_read_runs_with_the_prefix_too(tmp_path):
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        h = await a.start(spec(tmp_path, main_checkout=True, allowed_tools=["Read"]))
        await collect(a, h)
        return await sdk.clients[0].call_tool_gate("Bash", {"command": "git status"})

    r = asyncio.run(go())
    assert r.updated_input["command"].endswith("\ngit status") and r.updated_input["command"].startswith("builtin cd -- ")


def _decide(hook, cmd):
    return asyncio.run(hook({"tool_name": "Bash", "tool_input": {"command": cmd}}, "t1", None))


@pytest.mark.parametrize("cmd", __import__("tests.test_readonly", fromlist=["LEAKED"]).LEAKED)
def test_read_only_role_hook_denies_every_command_with_a_word_that_is_not_a_listed_program(tmp_path, cmd):
    a, h, c, hook = _plan_hook(tmp_path, ["Read", "Bash(git diff*)"])
    assert _decide(hook, cmd)["hookSpecificOutput"]["permissionDecision"] == "deny", cmd


@pytest.mark.parametrize("cmd", ["mapfile -c 1 -C eval a < <(printf ';c%s ..' d)", "fc -e : -1", "-", "1",
                                 "git -c a=b log", "./cat a", "cat a; r x=c xd"])
def test_a_command_with_an_unlisted_word_leaves_a_program_class_in_its_audit_shape(tmp_path, cmd):
    from moshpit.workers.claude import NO_BUILD_DENY
    a, h, c, hook = _plan_hook(tmp_path, ["Read"])
    out = _decide(hook, cmd)
    assert out["hookSpecificOutput"]["permissionDecisionReason"] == NO_BUILD_DENY
    ev = next(e for e in a._get(h).queue._queue if e is not None and e.kind == "guard_deny")
    assert "program" in ev.data["classes"] and set(ev.data) == {"first_word", "classes", "length"}


@pytest.mark.parametrize("cmd", __import__("tests.test_readonly", fromlist=["ASKABLE"]).ASKABLE)
def test_read_only_role_hook_lets_listed_reads_through_to_the_gate(tmp_path, cmd):
    a, h, c, hook = _plan_hook(tmp_path, ["Read"])
    assert _decide(hook, cmd) == ASK, cmd


def test_the_deny_message_names_the_listed_programs_rule():
    from moshpit.workers.claude import NO_BUILD_DENY
    assert "listed" in NO_BUILD_DENY and "eval" in NO_BUILD_DENY and "quoted or not" not in NO_BUILD_DENY


def test_a_program_a_human_added_is_askable_in_a_read_only_role(tmp_path):
    from moshpit.workers.readonly import DEFAULT_PROGRAMS
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go(programs):
        h = await a.start(spec(tmp_path, mode="plan", allowed_tools=["Read"], read_programs=programs))
        await collect(a, h)
        return sdk.clients[-1].options.hooks["PreToolUse"][0].hooks[0]

    cmd = "column -t a"  # not a plain read of the guard's own list
    assert _decide(asyncio.run(go(DEFAULT_PROGRAMS)), cmd)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert _decide(asyncio.run(go(DEFAULT_PROGRAMS | {"column"})), cmd) == ASK


def test_role_rules_still_run_tests_but_not_with_an_unlisted_part(tmp_path):
    a, h, c, hook = _plan_hook(tmp_path, ["Read", "Bash(uv run*)"])
    assert _decide(hook, "uv run pytest -q") == ASK
    for cmd in ("uv run pytest; mapfile -c 1 -C eval a < <(printf x)", "uv run pytest && fc -e : -1",
                "cat a && uv run pytest", "uv run pytest -q 2>&1 | tail -5"):
        assert _decide(hook, cmd)["hookSpecificOutput"]["permissionDecision"] == "deny", cmd


REVIEWER_RULES = ["Read", "Grep", "Glob", "Bash(git diff*)", "Bash(git log*)", "Bash(git show*)"]


@pytest.mark.parametrize("cmd", ["git difftool -y -x ./script HEAD~1", "git diff --output=../x", "git log --output=x",
                                 "git show --textconv x", "git diff --ext-diff", "git difftool -x ./s",
                                 "git diff --stat | git difftool -x ./s", "git -C sub log"])
def test_the_reviewer_rules_do_not_let_a_difftool_or_an_output_option_through(tmp_path, cmd):
    a, h, c, hook = _plan_hook(tmp_path, REVIEWER_RULES)
    assert _decide(hook, cmd)["hookSpecificOutput"]["permissionDecision"] == "deny", cmd


def test_the_reviewer_rules_still_let_the_reads_a_reviewer_does_through(tmp_path):
    a, h, c, hook = _plan_hook(tmp_path, REVIEWER_RULES)
    for cmd in ("git diff main...branch --stat", "git log -p --oneline", "git show HEAD:x", "cat a | head"):
        assert _decide(hook, cmd) == ASK, cmd


def test_a_rule_pattern_covers_a_command_up_to_a_word_boundary_only():
    from moshpit.workers.claude import tool_allowed
    rules = ["Read", "Bash(git diff*)"]
    assert tool_allowed(rules, "Bash", {"command": "git diff"})
    assert tool_allowed(rules, "Bash", {"command": "git diff --stat HEAD"})
    assert not tool_allowed(rules, "Bash", {"command": "git difftool -y -x ./script HEAD~1"})
    assert tool_allowed(["Bash(pytest*)"], "Bash", {"command": "pytest -q"})
    assert not tool_allowed(["Bash(pytest*)"], "Bash", {"command": "pytester"})


def _build_hook(tmp_path, mode, **kw):
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        h = await a.start(spec(tmp_path, mode=mode, **kw))
        await collect(a, h)

    asyncio.run(go())
    return sdk.clients[0].options.hooks["PreToolUse"][0].hooks[0]


def _read_guard_rows(tmp_path):
    """Command -> the reason constant the agent must be told. Every reason constant needs a row."""
    from moshpit.workers import claude as c
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    deep = tmp_path / "deep"
    for _ in range(60):  # a symlink to a 60-deep dir: each word walks about 60 components
        deep = deep / "d"
    deep.mkdir(parents=True)
    (tmp_path / "dl").symlink_to(deep)
    return {
        "ls " + " ".join(f"f{i}" for i in range(600)): c.TOO_MANY_PATHS,  # 600 words in its own workdir
        "ls " + " ".join(f"dl/f{i}" for i in range(120)): c.TOO_MANY_PATHS,  # 120 words, over the step budget
        "cat loop/x": c.PATH_UNCHECKABLE,  # symlink loop
        "cat " + "a/" * 70 + "x": c.PATH_UNCHECKABLE,  # too many components
        "cat ~nosuchuserFAKE/x": c.PATH_UNCHECKABLE,
        "cat /elsewhere/secret": c.OUTSIDE_DENY,  # the only row that says "Outside your workdir"
        "IFS=$'\\n'": c.NEEDS_PARSER_DENY,
        "cat a\x01b": c.CONTROL_CHAR_DENY,
        "echo " + "a" * 8200: c.COMMAND_TOO_LONG_DENY,
    }


def test_the_bash_hook_tells_the_agent_the_reason_the_read_guard_refused(tmp_path):
    from moshpit.workers import claude as c
    rows = _read_guard_rows(tmp_path)
    assert set(rows.values()) == set(c.READ_DENY_REASONS), "a reason constant with no row"
    hook = _build_hook(tmp_path, "build", deny_read=("/elsewhere",))
    for cmd, reason in rows.items():
        out = _decide(hook, cmd)["hookSpecificOutput"]
        assert out["permissionDecision"] == "deny", cmd[:30]
        assert out["permissionDecisionReason"] == reason, cmd[:30]
        assert ("Outside your workdir" in out["permissionDecisionReason"]) == (reason == c.OUTSIDE_DENY)


def test_the_read_guard_never_returns_a_word_or_path_only_a_reason_constant(tmp_path):
    from moshpit.workers import claude as c
    for cmd in _read_guard_rows(tmp_path):
        assert c.bash_reads_denied(cmd, ("/elsewhere",), str(tmp_path)) in c.READ_DENY_REASONS, cmd[:30]


HOSTILE = {
    "backslashes": "\\" * 1_000_000,
    "escaped-space": "a\\ " * 340_000,
    "nested-quotes": "'\"" * 500_000,
    "dollar-paren": "$(" * 500_000,
    "git-then-backslashes": "git status; " + "\\" * 1_000_000,
}


@pytest.mark.parametrize("mode", ["build", "plan"])
@pytest.mark.parametrize("kind", HOSTILE)
def test_the_hook_denies_a_huge_command_at_once_in_every_role(tmp_path, mode, kind):
    hook = _build_hook(tmp_path, mode)
    out = _decide(hook, HOSTILE[kind])
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert _reason(out) == _cap_message()


def _cap_message():
    from moshpit.shellwords import MAX_COMMAND
    return f"Command is longer than {MAX_COMMAND} characters (the limit). Write the script to a file and run the file."


def _reason(out):
    return out.get("hookSpecificOutput", {}).get("permissionDecisionReason", "")


@pytest.mark.parametrize("mode", ["build", "plan"])
def test_the_cap_boundary_in_a_role_allows_8192_and_denies_8193_with_the_message(tmp_path, mode):
    from moshpit.shellwords import MAX_COMMAND
    hook = _build_hook(tmp_path, mode)
    at_cap = "echo " + "a" * (MAX_COMMAND - 5)
    over = "echo " + "a" * (MAX_COMMAND - 4)
    assert (len(at_cap), len(over)) == (8192, 8193)
    assert _reason(_decide(hook, at_cap)) != _cap_message()
    if mode == "build":
        assert _decide(hook, at_cap) == {"continue_": True}
    out = _decide(hook, over)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert _reason(out) == _cap_message()




@pytest.mark.parametrize("path", [".git", "{wt}/.git", ".git/config", "sub/.git/hooks/pre-commit", ".GIT/config",
                                  "a/../.git", "into-git/config", "named/.git/config"])
def test_no_edit_tool_writes_git_metadata_even_when_the_role_may_edit(tmp_path, path):
    """git reads `.git` (also a worktree's one-line pointer file) before any command, so the file tools never write it."""
    wt = tmp_path / "wt"
    for d in (wt / "real.git-data" / ".git", wt / "named", wt / "plain"):
        d.mkdir(parents=True)
    (wt / "into-git").symlink_to(wt / "real.git-data" / ".git")  # an innocent name that leads into a .git
    (wt / "named" / ".git").symlink_to(wt / "plain")  # a .git name that leads elsewhere
    sdk = FakeSDK()
    a = ClaudeAdapter(sdk)

    async def go():
        h = await a.start(spec(wt, allowed_tools=["Write", "Edit"]))
        await collect(a, h)
        c = sdk.clients[0]
        refused = await c.call_tool_gate("Write", {"file_path": path.format(wt=wt)})
        await a.stop(h)
        return refused

    refused = asyncio.run(go())
    assert isinstance(refused, PermissionResultDeny) and ".git" in refused.message


@pytest.mark.parametrize("last", ["wait", "exit"], ids=["claude waits", "claude ended"])
def test_a_login_check_that_is_given_up_leaves_no_process_behind(tmp_path, monkeypatch, last):
    pids = tmp_path / "pids"
    fake = tmp_path / "bin" / "claude"
    fake.parent.mkdir()
    fake.write_text(f"#!/bin/sh\nsleep 600 &\necho $$ $! > '{pids}.part'\nmv '{pids}.part' '{pids}'\n{last}\n")
    fake.chmod(0o755)
    monkeypatch.setattr(claude_adapter, "resolve_cli", lambda: str(fake))

    async def go():
        check = asyncio.create_task(ClaudeAdapter(FakeSDK()).check(None))
        await until_async(pids.exists, what="the check is waiting")
        if last == "exit":
            await until_async(lambda: not _alive(int(pids.read_text().split()[0])), what="claude has ended")
        check.cancel()
        with pytest.raises(asyncio.CancelledError):
            await check
        await until_async(lambda: not any(_alive(int(p)) for p in pids.read_text().split()), what="nothing is left")

    asyncio.run(go())


@pytest.mark.parametrize("last", ["wait", "exit"], ids=["claude waits", "claude ended"])
@pytest.mark.parametrize("cancels", [1, 2], ids=["once", "twice"])  # a time limit, then the server stops
def test_a_login_check_given_up_while_claude_is_still_starting_leaves_nothing(tmp_path, monkeypatch, last, cancels):
    """The cancel comes before asyncio has connected the pipes, and the child is collected late: the order in which
    asyncio's own cleanup waits for those pipes for ever."""
    pids = tmp_path / "pids"
    fake = tmp_path / "bin" / "claude"
    fake.parent.mkdir()
    fake.write_text(f"#!/bin/sh\nsleep 600 &\necho $$ $! > '{pids}.part'\nmv '{pids}.part' '{pids}'\n{last}\n")
    fake.chmod(0o755)
    monkeypatch.setattr(claude_adapter, "resolve_cli", lambda: str(fake))
    collect = threading.Event()
    connect = asyncio.BaseEventLoop.connect_read_pipe
    waitpid = asyncio.ThreadedChildWatcher._do_waitpid

    def collect_late(self, *args):
        collect.wait(10)
        waitpid(self, *args)

    monkeypatch.setattr(asyncio.ThreadedChildWatcher, "_do_waitpid", collect_late)

    async def go():
        pipes = asyncio.Event()

        async def connect_late(self, *args):
            await pipes.wait()
            return await connect(self, *args)

        monkeypatch.setattr(asyncio.BaseEventLoop, "connect_read_pipe", connect_late)
        asyncio.set_child_watcher(asyncio.ThreadedChildWatcher())
        check = asyncio.create_task(ClaudeAdapter(FakeSDK()).check(None))
        await until_async(pids.exists, what="the check is waiting")
        if last == "exit":
            await until_async(lambda: not _alive(int(pids.read_text().split()[0])), what="claude has ended")
        for _ in range(cancels):
            check.cancel()
            await asyncio.sleep(0.1)  # the cancel is taken
        collect.set()
        asyncio.get_running_loop().call_later(0.5, pipes.set)
        done, _ = await asyncio.wait({check}, timeout=WAIT_S)  # the usual wait (tests/waiting.py)
        assert done and check.cancelled()
        await until_async(lambda: not any(_alive(int(p)) for p in pids.read_text().split()), what="nothing is left")

    try:
        asyncio.run(go())
    finally:
        collect.set()
        asyncio.set_child_watcher(None)
        for pid in pids.read_text().split() if pids.exists() else []:
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pid), signal.SIGKILL)


def test_a_login_check_given_up_does_not_wait_for_ever_for_a_child_that_left_its_group(tmp_path, monkeypatch):
    pids = tmp_path / "pids"
    fake = tmp_path / "bin" / "claude"
    fake.parent.mkdir()
    fake.write_text(f"#!/bin/sh\nsetsid sleep 600 &\necho $! > '{pids}.part'\nmv '{pids}.part' '{pids}'\nwait\n")
    fake.chmod(0o755)
    monkeypatch.setattr(claude_adapter, "resolve_cli", lambda: str(fake))
    monkeypatch.setattr(claude_adapter, "STOP_GRACE_S", 0.2)

    async def go():
        check = asyncio.create_task(ClaudeAdapter(FakeSDK()).check(None))
        await until_async(pids.exists, what="the check is waiting")
        check.cancel()
        done, _ = await asyncio.wait({check}, timeout=WAIT_S)  # the usual wait (tests/waiting.py)
        assert done and check.cancelled()

    try:
        asyncio.run(go())
    finally:
        for pid in pids.read_text().split() if pids.exists() else []:
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pid), signal.SIGKILL)


def test_a_login_check_given_up_while_a_start_that_fails_is_under_way_is_still_given_up(tmp_path, monkeypatch, caplog):
    fake = tmp_path / "bin" / "claude"
    fake.parent.mkdir()
    fake.write_text("#!/no/such/shell\n")
    fake.chmod(0o755)
    monkeypatch.setattr(claude_adapter, "resolve_cli", lambda: str(fake))

    async def go():
        check = asyncio.create_task(ClaudeAdapter(FakeSDK()).check(None))
        await asyncio.sleep(0)  # the start is under way and has not failed yet
        check.cancel()
        with pytest.raises(asyncio.CancelledError):
            await check

    asyncio.run(go())
    assert not [r for r in caplog.records if r.levelname == "ERROR"]  # the failed start is nobody's error to report
