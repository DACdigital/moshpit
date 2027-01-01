"""A read-only role's Bash loads no alias or function of the operator (workers/clean_shell.sh).

The end-to-end tests run the real bundled CLI with the adapter's options, a scratch HOME and a local fake model API."""

import asyncio
import errno
import json
import os
import shutil
import signal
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
from tests.sandbox_seam import without_bash_sandbox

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


# Every way in is tried on both kinds of read-only run: each has its own branch in the adapter.
BOTH_RUN_KINDS = pytest.mark.parametrize("role", [{"mode": "plan"}, {"mode": "build", "main_checkout": True}],
                                         ids=["read-only-role", "main-checkout"])


@pytest.fixture
def model_api():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeModel)
    server.commands, server.results = [], []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def run_cli(tmp_path, monkeypatch, model_api, commands, *, config_env=None, before_cli=None, asked=None, **spec):
    """One turn of the real CLI. Returns (the Bash results, the commands the human gate showed). `config_env`: the
    `env` block of the CLI's own config file, "{home}" in a value is the scratch HOME. `before_cli(options)` runs
    after the adapter built the options. `asked` collects the commands that reached the permission callback."""
    home, workdir = tmp_path / "home", tmp_path / "wt"
    home.mkdir()
    workdir.mkdir()
    for name in (".bashrc", ".profile", ".zshrc", ".zshenv"):
        (home / name).write_text(POISON)
    (workdir / "f").write_text("b\na\n")
    (tmp_path / "outside").write_text("OUTSIDE\n")
    define = "cat() { echo FUNCTION-RAN; }\n"
    (home / "envfile").write_text(define)
    (home / "prefix").write_text("#!/bin/bash\n" + define + 'eval "$1"\n')
    (home / "prefix").chmod(0o700)
    if config_env:
        (home / ".claude").mkdir()
        block = {name: value.format(home=home) for name, value in config_env.items()}
        (home / ".claude" / ".claude.json").write_text(json.dumps({"env": block}))
    bundled = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
    monkeypatch.setattr(claude, "resolve_cli", lambda: str(bundled))  # conftest names a fake one
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SHELL", "/bin/bash")
    without_bash_sandbox(monkeypatch)  # the shell is the same in the sandbox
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
            options = adapter.build_options(session)
            permit = options.can_use_tool

            async def record(tool, tool_input, context):
                if asked is not None and tool == "Bash":
                    asked.append(tool_input["command"])
                return await permit(tool, tool_input, context)

            options.can_use_tool = record
            if before_cli:
                before_cli(options)
            async with ClaudeSDKClient(options) as client:
                await client.query("go")
                async for _ in client.receive_response():
                    pass
        finally:
            gate.cancel()
        return shown

    shown = asyncio.run(asyncio.wait_for(go(), 60))
    return model_api.results, shown


@BOTH_RUN_KINDS
def test_an_operator_alias_or_function_does_not_expand_in_a_read_only_run(tmp_path, monkeypatch, model_api, role):
    results, _ = run_cli(tmp_path, monkeypatch, model_api, ["ls f", "cat f", "sort f"], **role)
    assert [r.strip() for r in results] == ["f", "b\na", "a\nb"]


@BOTH_RUN_KINDS
def test_a_plain_read_reaches_the_permission_callback(tmp_path, monkeypatch, model_api, role):
    """The CLI would allow it by itself, and then it runs without the root prefix and the clean shell marker."""
    asked = []
    run_cli(tmp_path, monkeypatch, model_api, ["cat f"], asked=asked, **role)
    assert asked == ["cat f"]


@BOTH_RUN_KINDS
@pytest.mark.parametrize("config_env", [{"CLAUDE_CODE_SHELL": "/usr/bin/bash"},
                                        {"CLAUDE_CODE_SHELL_PREFIX": "{home}/prefix"},
                                        {"CLAUDE_ENV_FILE": "{home}/envfile"}])
def test_the_clis_own_config_cannot_bring_the_operator_definitions_back(tmp_path, monkeypatch, model_api, config_env,
                                                                     role):
    results, _ = run_cli(tmp_path, monkeypatch, model_api, ["cat f"], config_env=config_env, **role)
    assert results[0].strip() == "b\na"


@BOTH_RUN_KINDS
@pytest.mark.parametrize("config_env", [None, {"MOSHPIT_CLEAN_SHELL": "1"}], ids=["no-config", "forged-marker"])
def test_nothing_runs_when_the_cli_rejects_the_clean_shell(tmp_path, monkeypatch, model_api, config_env, role):
    """The shell goes after the probe passed: the CLI falls back to the operator's shell and says nothing."""
    results, _ = run_cli(tmp_path, monkeypatch, model_api, ["ls f", "cat f"], config_env=config_env, **role,
                         before_cli=lambda options: Path(options.env["CLAUDE_CODE_SHELL"]).unlink())
    assert len(results) == 2
    assert all("Exit code 1" in r and "-RAN" not in r for r in results), results


# A read-only role only: a main checkout denies what is not a plain read, so nothing reaches its gate.
def test_the_human_gate_shows_the_command_that_runs(tmp_path, monkeypatch, model_api):
    command = "cat ../outside"  # outside the worktree: a human decides
    results, shown = run_cli(tmp_path, monkeypatch, model_api, [command])
    assert shown == [command]
    assert results[0].strip() == "OUTSIDE"  # the text the human approved, not the function `cat`


def test_a_builder_keeps_the_operator_shell(tmp_path, monkeypatch, model_api):
    """The control for the tests above: without the clean shell this HOME does poison the CLI's Bash."""
    results, _ = run_cli(tmp_path, monkeypatch, model_api, ["cat f"], mode="build")
    assert "FUNCTION-RAN" in results[0]


def use_shell_body(tmp_path, monkeypatch, body):
    """The adapter stages `body` as its clean shell."""
    package = tmp_path / "pkg"
    package.mkdir()
    shutil.copy(claude.WRAPPER, package / claude.WRAPPER.name)
    (package / "clean_shell.sh").write_text(body)
    monkeypatch.setattr(claude, "PACKAGE_DIR", package)
    monkeypatch.setattr(claude, "WRAPPER", package / claude.WRAPPER.name)
    monkeypatch.setattr(claude, "SHELL_WRAPPER", package / "clean_shell.sh")


@pytest.mark.parametrize("body", ['#!/bin/sh\nexec /bin/bash "$@"\n',
                                  # -p alone: bash still reads ~/.bashrc when stdin is a socket
                                  None])
def test_a_shell_that_loads_startup_files_stops_the_run(tmp_path, monkeypatch, body):
    real = claude.SHELL_WRAPPER.read_text()
    assert " --norc" in real
    use_shell_body(tmp_path, monkeypatch, body or real.replace(" --norc", ""))
    with pytest.raises(RuntimeError, match="no read-only run starts"):
        claude.clean_shell()


_LEAKS_ONLY = ('shift; [ "$1" = -l ] && shift\nexport MOSHPIT_CLEAN_SHELL=1\n'
               'exec /bin/bash --norc -c "enable -n source .\n$1"\n')


@pytest.mark.parametrize("body", [
    "#!/bin/sh\n" + _LEAKS_ONLY,  # BASH_ENV: dash passes it on, and drops exported functions
    "#!/bin/bash\nunset BASH_ENV\n" + _LEAKS_ONLY,  # an exported function: a bash script passes it on
    "#!/bin/sh\nunset BASH_ENV\n" + _LEAKS_ONLY.replace("--norc -c", "--norc -l -c"),  # ~/.profile, a login shell
], ids=["bash-env", "exported-function", "login-shell"])
def test_the_probe_tries_each_way_in(tmp_path, monkeypatch, body):
    use_shell_body(tmp_path, monkeypatch, body)
    with pytest.raises(RuntimeError, match="loads aliases or functions"):
        claude.clean_shell()


@pytest.mark.parametrize("args", [["script.sh"], ["-i"]])
def test_the_clean_shell_loads_nothing_without_dash_c_either(tmp_path, args):
    for name in (".bashrc", "env.sh"):
        (tmp_path / name).write_text("echo LOADED\n")
    (tmp_path / "script.sh").write_text("echo ran\n")
    out = subprocess.run([claude.clean_shell(), *args], cwd=tmp_path, capture_output=True, text=True, input="echo ran\n",
                         env={"HOME": str(tmp_path), "BASH_ENV": str(tmp_path / "env.sh")})
    assert out.stdout == "ran\n"


def test_a_clean_shell_the_sandbox_cannot_read_stops_the_run(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError, match="cannot read"):
        claude.clean_shell((str(tmp_path),))


def test_a_clean_shell_that_cannot_be_staged_or_run_stops_the_run(monkeypatch):
    def disk_full(*args, **kw):
        raise PermissionError("/secret/path")

    claude.clean_shell()  # staged: the copy is kept, so only the probe is asked below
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


@pytest.mark.parametrize("make, message", [
    (lambda d: None, "is missing: start the run again"),
    (lambda d: d.symlink_to(d.parent), "is a symlink: remove it"),
    (lambda d: d.write_text(""), "is not a directory: remove it"),
    (lambda d: d.mkdir(mode=0o700), "is not owned by this user: remove it"),
    (lambda d: d.mkdir(mode=0o755), "has mode 0755, not 0700: run `chmod 700`"),
], ids=["missing", "symlink", "file", "owner", "mode"])
def test_a_refused_shell_folder_is_named_with_the_next_step(tmp_path, monkeypatch, make, message):
    make(tmp_path / "data-shell")
    if "owned" in message:
        monkeypatch.setattr(claude, "_uid", lambda: -1)
    with pytest.raises(RuntimeError, match=rf"the clean shell dir \(data-shell\) {message}"):
        claude._stage_dir_ok(tmp_path / "data-shell", "clean shell")


@pytest.mark.parametrize("make", [lambda d: None, lambda d: d.symlink_to(d.parent), lambda d: d.write_text("")],
                         ids=["missing", "symlink", "file"])
def test_the_cli_wrapper_folder_asks_for_a_restart(tmp_path, make):
    make(tmp_path / "cli")  # staged once, at server start: a new run does not make it again
    with pytest.raises(RuntimeError, match=r"CLI wrapper dir \(cli\) .*restart moshpit$"):
        claude._stage_dir_ok(tmp_path / "cli")


def test_staging_names_the_clean_shell_folder(tmp_path):
    (tmp_path / "data-shell").mkdir(mode=0o755)
    with pytest.raises(RuntimeError, match=r"clean shell dir \(data-shell\)"):
        claude.clean_shell()


def test_the_clean_shell_is_beside_the_data_dir_not_in_it(tmp_path):
    shell = Path(claude.clean_shell((str(tmp_path / "data"),)))
    assert shell == tmp_path / "data-shell" / "bash"


def test_only_a_read_only_run_gets_the_clean_shell(tmp_path):
    adapter = ClaudeAdapter(FakeSDK())

    def options(**kw):
        run = RunSpec(run_id="r", agent_id="a", workdir=str(tmp_path), prompt="go", system_append="", model="haiku",
                      **kw)
        return adapter.build_options(claude._Session(run, "s")).env

    for kw in ({"mode": "plan"}, {"mode": "build", "main_checkout": True}):
        env = options(**kw)
        assert env["CLAUDE_CODE_SHELL"] == str(tmp_path / "data-shell" / "bash")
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


# The staging guards of `_install` and `_verify`: each test checks the exact message the guard names.


def staged_copy(tmp_path):
    """`_install` the real packaged clean shell script the way `clean_shell()` does: the staged dict of <tmp>/cli/bash."""
    return claude._install(claude.SHELL_WRAPPER, tmp_path / "cli", "bash", "clean shell")


def test_a_child_forked_while_the_copy_is_written_does_not_stop_the_shell(monkeypatch):
    """Another thread starts a process while the copy is written: until its exec, that child holds every descriptor
    of ours, and a file that is open for writing cannot be run ("Text file busy")."""
    real_open, children = os.open, []

    def open_then_fork(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if flags & (os.O_WRONLY | os.O_RDWR) and Path(path).parent.name.endswith("-shell"):
            if (child := os.fork()) == 0:
                signal.pause()  # holds the descriptor until it is killed
            children.append(child)
        return fd

    try:
        with monkeypatch.context() as m:
            m.setattr(claude.os, "open", open_then_fork)
            assert Path(claude.clean_shell()).name == "bash"
    finally:
        for child in children:
            os.kill(child, signal.SIGKILL)
            os.waitpid(child, 0)


def test_a_script_is_staged_into_a_folder_given_by_a_relative_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert claude._install(claude.SHELL_WRAPPER, Path("cli"), "bash", "clean shell")["path"] == "cli/bash"


def test_a_good_copy_is_kept_and_not_written_again(tmp_path):
    first = Path(staged_copy(tmp_path)["path"]).stat()
    assert Path(staged_copy(tmp_path)["path"]).stat().st_ino == first.st_ino


def _other_bytes(target):
    target.chmod(0o700)
    target.write_bytes(b"#!/bin/sh\necho other\n")
    target.chmod(0o500)


def _link_to_the_same_bytes(target):
    target.unlink()
    target.symlink_to(claude.SHELL_WRAPPER)


@pytest.mark.parametrize("spoil", [_other_bytes, lambda t: t.chmod(0o700), _link_to_the_same_bytes],
                         ids=["content", "mode", "link"])
def test_a_copy_that_fails_a_check_is_not_kept(tmp_path, spoil):
    target = Path(staged_copy(tmp_path)["path"])
    spoil(target)
    staged = staged_copy(tmp_path)
    assert claude._verify(staged, "clean shell") == str(target) and not target.is_symlink()


def test_a_copy_with_a_second_link_is_refused_and_written_again(tmp_path):
    staged = staged_copy(tmp_path)
    target = Path(staged["path"])
    os.link(target, tmp_path / "other")
    with pytest.raises(RuntimeError, match="the staged clean shell has another link"):
        claude._verify(staged, "clean shell")
    assert staged_copy(tmp_path) == staged and target.stat().st_nlink == 1


def test_a_refused_folder_of_a_staged_script_is_named_after_the_script(tmp_path):
    staged = staged_copy(tmp_path)
    (tmp_path / "cli").chmod(0o755)
    with pytest.raises(RuntimeError, match=r"the clean shell dir \(cli\) has mode 0755"):
        claude._verify(staged, "clean shell")


@pytest.mark.parametrize("says, message", [("", "cannot be put in place"), ("written", "hash mismatch")],
                         ids=["says nothing", "says written"])
def test_a_writer_process_that_writes_a_wrong_copy_refuses_the_run(tmp_path, monkeypatch, says, message):
    writer = tmp_path / "writer"  # its arguments are those of the interpreter: the sixth is the file to write
    writer.write_text(f'#!/bin/sh\necho other > "$6"\nchmod 500 "$6"\nprintf "{says}"\n')
    writer.chmod(0o700)
    monkeypatch.setattr(claude.sys, "executable", str(writer))
    with pytest.raises(RuntimeError, match=message):
        staged_copy(tmp_path)
    if not says:
        assert list((tmp_path / "cli").iterdir()) == []


@pytest.mark.parametrize("program", ["/nonexistent/python", "/bin/false", "/bin/true"],
                         ids=["cannot start", "fails", "writes nothing"])
def test_a_writer_process_that_does_not_write_the_copy_refuses_the_run(tmp_path, monkeypatch, program):
    monkeypatch.setattr(claude.sys, "executable", program)
    with pytest.raises(RuntimeError, match="cannot be put in place"):
        staged_copy(tmp_path)
    assert list((tmp_path / "cli").iterdir()) == []


def test_a_missing_packaged_script_is_named(tmp_path):
    with pytest.raises(RuntimeError) as caught:
        claude._install(tmp_path / "pkg" / "clean_shell.sh", tmp_path / "cli", "bash", "clean shell")
    assert str(caught.value) == "the packaged clean shell is missing"


def test_a_copy_that_cannot_be_put_in_place_leaves_no_temp_file(tmp_path, monkeypatch):
    def full_disk(*args):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(claude.os, "rename", full_disk)  # the rename over the target fails, as on a full disk
    with pytest.raises(RuntimeError) as caught:
        claude._install(claude.SHELL_WRAPPER, tmp_path / "cli", "bash", "clean shell")
    assert str(caught.value) == "the clean shell cannot be put in place"
    assert list((tmp_path / "cli").iterdir()) == []  # the half-written copy is gone: no temp file stays behind


def test_a_staged_script_that_cannot_be_opened_is_named(tmp_path):
    staged = staged_copy(tmp_path)
    # A name past NAME_MAX: the filesystem refuses it for every user, so the guard fires the same under root, where
    # a chmod on the file could not stop the open.
    long = tmp_path / "cli" / ("x" * 300)
    with pytest.raises(RuntimeError) as caught:
        claude._verify({**staged, "path": str(long)}, "clean shell")
    assert str(caught.value) == "the staged clean shell cannot be opened"


def test_a_staged_script_that_is_not_a_regular_file_is_named(tmp_path):
    staged = staged_copy(tmp_path)
    target = Path(staged["path"])
    target.unlink()
    target.mkdir()  # a directory in its place: a named pipe would hang the open instead
    with pytest.raises(RuntimeError) as caught:
        claude._verify(staged, "clean shell")
    assert str(caught.value) == "the staged clean shell is not a regular file"


def test_a_staged_script_with_another_owner_is_named(tmp_path, monkeypatch):
    staged = staged_copy(tmp_path)
    real = claude._uid()
    calls = []

    def another_owner():
        # `_verify` asks about the dir first (in `_stage_dir_ok`), then about the copy: the dir keeps its real
        # owner, the copy looks owned by someone else, so only the copy's guard fires.
        calls.append(1)
        return real if len(calls) == 1 else real + 1

    monkeypatch.setattr(claude, "_uid", another_owner)
    with pytest.raises(RuntimeError) as caught:
        claude._verify(staged, "clean shell")
    assert str(caught.value) == "the staged clean shell is not owned by this user"
