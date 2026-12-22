"""A read-only role's Bash loads no alias or function of the operator (workers/clean_shell.sh).

The end-to-end tests run the real bundled CLI with the adapter's options, a scratch HOME and a local fake model API."""

import asyncio
import json
import shutil
import subprocess
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import claude_agent_sdk
import pytest
from claude_agent_sdk import ClaudeSDKClient

from moshpit.workers import claude
from moshpit.workers.base import Decision, RunSpec
from moshpit.workers.claude import ClaudeAdapter  # names new here go through `claude.`: a test must run on main
from tests.fakes import FakeSDK

POISON = ("alias ls='echo ALIAS-RAN'\n"
          "cat() { echo FUNCTION-RAN; }\n"
          "sort() { echo FUNCTION-RAN; }\n")


class FakeModel(BaseHTTPRequestHandler):
    """Asks for one Bash call per command of `server.commands`, then ends the turn and keeps the results."""

    def log_message(self, *args):
        pass

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        if "count_tokens" in self.path:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"input_tokens":1}')
            return
        done = [c for m in body["messages"] if isinstance(m["content"], list) for c in m["content"]
                if c.get("type") == "tool_result"]
        commands = self.server.commands
        if any(t.get("name") == "Bash" for t in body.get("tools", [])) and len(done) < len(commands):
            start = {"type": "tool_use", "id": f"toolu_{len(done)}", "name": "Bash", "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps({"command": commands[len(done)]})}
            stop = "tool_use"
        else:
            self.server.results[:] = [str(c["content"]) for c in done] or self.server.results
            start, delta, stop = {"type": "text", "text": ""}, {"type": "text_delta", "text": "ok"}, "end_turn"
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        message = {"id": f"msg_{len(done)}", "type": "message", "role": "assistant", "model": "haiku", "content": [],
                   "stop_reason": None, "usage": {"input_tokens": 1, "output_tokens": 1}}
        for kind, data in (("message_start", {"message": message}),
                           ("content_block_start", {"index": 0, "content_block": start}),
                           ("content_block_delta", {"index": 0, "delta": delta}),
                           ("content_block_stop", {"index": 0}),
                           ("message_delta", {"delta": {"stop_reason": stop}, "usage": {"output_tokens": 1}}),
                           ("message_stop", {})):
            self.wfile.write(f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n".encode())


@pytest.fixture
def model_api():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeModel)
    server.commands, server.results = [], []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def run_cli(tmp_path, monkeypatch, model_api, commands, **spec):
    """One turn of the real CLI. Returns (the Bash results, the commands the human gate showed)."""
    home, workdir = tmp_path / "home", tmp_path / "wt"
    home.mkdir()
    workdir.mkdir()
    for name in (".bashrc", ".profile", ".zshrc", ".zshenv"):
        (home / name).write_text(POISON)
    (workdir / "f").write_text("b\na\n")
    (tmp_path / "outside").write_text("OUTSIDE\n")
    bundled = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
    monkeypatch.setattr(claude, "resolve_cli", lambda: str(bundled))  # conftest names a fake one
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SHELL", "/bin/bash")
    monkeypatch.setenv("MOSHPIT_BASH_SANDBOX", "0")  # CI has no bubblewrap; the shell is the same in the sandbox
    model_api.commands = commands
    env = {"ANTHROPIC_API_KEY": "sk-ant-fake", "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{model_api.server_port}",
           "CLAUDE_CONFIG_DIR": str(home / ".claude"), "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
    spec = {"mode": "plan", **spec}
    run = RunSpec(run_id="r", agent_id="a", workdir=str(workdir), prompt="go", system_append="", model="haiku",
                  env=env, max_turns=10, **spec)

    async def go():
        # The options and callbacks the adapter builds, on an SDK client of our own: conftest keeps the adapter off the
        # real SDK (money, a seat), and neither is in play against the local fake API.
        adapter, shown = ClaudeAdapter(FakeSDK()), []
        session = claude._Session(run, str(uuid.uuid4()))

        async def approve():
            while True:
                event = await session.queue.get()
                if event.kind == "permission_request":
                    shown.append(event.data["input"]["command"])
                    session.pending[event.data["request_id"]].set_result(Decision(True))

        gate = asyncio.create_task(approve())
        try:
            async with ClaudeSDKClient(adapter.build_options(session)) as client:
                await client.query("go")
                async for _ in client.receive_response():
                    pass
        finally:
            gate.cancel()
        return shown

    shown = asyncio.run(asyncio.wait_for(go(), 60))
    return model_api.results, shown


@pytest.mark.parametrize("role", [{"mode": "plan"}, {"mode": "build", "main_checkout": True}])
def test_an_operator_alias_or_function_does_not_expand_in_a_read_only_run(tmp_path, monkeypatch, model_api, role):
    results, _ = run_cli(tmp_path, monkeypatch, model_api, ["ls f", "cat f", "sort f"], **role)
    assert [r.strip() for r in results] == ["f", "b\na", "a\nb"]


def test_the_human_gate_shows_the_command_that_runs(tmp_path, monkeypatch, model_api):
    command = "cat ../outside"  # outside the worktree: a human decides
    results, shown = run_cli(tmp_path, monkeypatch, model_api, [command])
    assert shown == [command]
    assert results[0].strip() == "OUTSIDE"  # the text the human approved, not the function `cat`


def test_a_builder_keeps_the_operator_shell(tmp_path, monkeypatch, model_api):
    """The control for the tests above: without the clean shell this HOME does poison the CLI's Bash."""
    results, _ = run_cli(tmp_path, monkeypatch, model_api, ["cat f"], mode="build")
    assert "FUNCTION-RAN" in results[0]


@pytest.mark.parametrize("body", ['#!/bin/sh\nexec /bin/bash "$@"\n',
                                  # -p alone: bash still reads ~/.bashrc when stdin is a socket
                                  None])
def test_a_shell_that_loads_startup_files_stops_the_run(tmp_path, monkeypatch, body):
    package = tmp_path / "pkg"
    package.mkdir()
    shutil.copy(claude.WRAPPER, package / claude.WRAPPER.name)
    real = claude.SHELL_WRAPPER.read_text()
    assert " --norc" in real
    (package / "clean_shell.sh").write_text(body or real.replace(" --norc", ""))
    monkeypatch.setattr(claude, "PACKAGE_DIR", package)
    monkeypatch.setattr(claude, "WRAPPER", package / claude.WRAPPER.name)
    monkeypatch.setattr(claude, "SHELL_WRAPPER", package / "clean_shell.sh")
    with pytest.raises(RuntimeError, match="no read-only run starts"):
        claude.clean_shell()


def test_a_clean_shell_the_sandbox_cannot_read_stops_the_run(tmp_path, monkeypatch):
    monkeypatch.setenv("MOSHPIT_BASH_SANDBOX", "1")
    with pytest.raises(RuntimeError, match="cannot read"):
        claude.clean_shell((str(tmp_path),))


def test_a_clean_shell_that_cannot_be_staged_or_run_stops_the_run(monkeypatch):
    def disk_full(*args, **kw):
        raise PermissionError("/secret/path")

    with monkeypatch.context() as m:
        m.setattr(claude.project_sandbox, "probe_shell", lambda *a, **kw: None)
        with pytest.raises(RuntimeError, match="does not run"):
            claude.clean_shell()
    monkeypatch.setattr(claude, "write_new_under", disk_full)
    with pytest.raises(RuntimeError, match="cannot be set up") as caught:
        claude.clean_shell()
    assert "/secret" not in str(caught.value)


def test_a_shell_probe_that_cannot_start_returns_nothing(tmp_path):
    assert claude.project_sandbox.probe_shell([str(tmp_path / "gone")], env={}, cwd=str(tmp_path)) is None


def test_the_clean_shell_is_beside_the_data_dir_not_in_it(tmp_path):
    shell = Path(claude.clean_shell((str(tmp_path / "data"),)))
    assert shell == tmp_path / "data-shell" / "bash"


def test_only_a_read_only_run_gets_the_clean_shell(tmp_path):
    adapter = ClaudeAdapter(FakeSDK())

    def options(**kw):
        run = RunSpec(run_id="r", agent_id="a", workdir=str(tmp_path), prompt="go", system_append="", model="haiku",
                      env={"CLAUDE_CODE_SHELL_PREFIX": "/bin/false"}, **kw)
        return adapter.build_options(claude._Session(run, "s")).env

    for kw in ({"mode": "plan"}, {"mode": "build", "main_checkout": True}):
        env = options(**kw)
        assert env["CLAUDE_CODE_SHELL"] == str(tmp_path / "data-shell" / "bash")
        assert "CLAUDE_CODE_SHELL_PREFIX" not in env
    assert "CLAUDE_CODE_SHELL" not in options(mode="build")


def test_a_read_only_command_does_not_run_in_another_shell(tmp_path):
    """The CLI falls back to the operator's shell, silently, when it rejects the one moshpit names."""
    (tmp_path / "f").write_text("RAN\n")
    command = claude.in_root({"command": "cat f"}, str(tmp_path), clean=True)["command"]

    def run(shell):
        return subprocess.run([shell, "-c", command], cwd=tmp_path, capture_output=True, text=True, env={})

    other = run("/bin/bash")
    assert other.returncode != 0 and other.stdout == ""
    assert run(claude.clean_shell()).stdout == "RAN\n"
