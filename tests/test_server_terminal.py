"""Ctrl-C in the server's terminal always stops the server: no agent CLI, forge tool or git push that it starts can reach
that terminal. One that can may switch its signals off, and Ctrl-C is then a plain character. Real pseudo-terminals."""

import asyncio
import contextlib
import fcntl
import logging
import os
import pty
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from moshpit.workers.claude import ClaudeAdapter, stage_wrapper
from tests.waiting import until

# The process gets the pseudo-terminal of its stdin as its own, as a command that a person starts. A test run started as a
# background job ignores SIGINT, and a child inherits that.
IN_TERMINAL = """import fcntl, signal, sys, termios
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
signal.signal(signal.SIGINT, signal.default_int_handler)
"""

# The real `moshpit serve`, with argv[1] as the CLI. At its start it asks that CLI for the usage of the seat; with "run" it
# also starts a run in a folder.
SERVER = IN_TERMINAL + """
import asyncio, moshpit, moshpit.api
from moshpit.workers import claude
from moshpit.workers.base import RunSpec
cli, folder, how = sys.argv[1:]
claude.resolve_cli = lambda: cli
make = moshpit.api.create_app
def create_app(*args, **kw):
    app = make(*args, **kw)
    async def start():
        app.state.run = asyncio.ensure_future(claude.ClaudeAdapter().start(RunSpec(
            run_id="r", agent_id="a", workdir=folder + "/work", system_append="", model="haiku", mode="build", prompt="")))
    if how == "run":
        app.router.on_startup.append(start)
    return app
moshpit.api.create_app = create_app
sys.argv[1:] = ["serve", "--db", folder + "/data/x.db", "--port", "0"]
moshpit.main()
"""

# A CLI that switches the signals of every terminal it can reach off, holds a lock and stays until its input ends.
CLI = """#!/bin/sh
[ "$1" = --version ] && echo "9.9.9 (Claude Code)" && exit 0
exec 9>'{folder}/held'
flock -s 9
(stty -isig -icanon -echo </dev/tty) 2>/dev/null
stty -isig -icanon -echo <&2 2>/dev/null
printf 'a word \\033[31mfrom the CLI\\n' >&2
[ "$PWD" = '{folder}/work' ] && touch '{folder}/run' || touch '{folder}/usage'
exec cat >/dev/null
"""

# What a tool finds: the terminal, or an input that is one.
PROBE = """#!/bin/sh
(: </dev/tty) 2>/dev/null && echo terminal
[ -t 0 ] && echo input
echo looked
"""
TOOLS = {
    "gh": "from moshpit.integrations import forge\nr = forge.default_runner([folder + '/git'], env={'PATH': '/usr/bin'})",
    "git push": "from moshpit.integrations import push\nr = push._git(folder, 'push', env={'PATH': folder + ':/usr/bin'})",
}


class Terminal:
    """A process in a pseudo-terminal of its own, and what that shows."""

    def __init__(self, code: str, *args: str, home: Path):
        self.master, slave = pty.openpty()
        try:
            self.proc = subprocess.Popen(
                [sys.executable, "-c", code, *args], stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
                env={"PATH": os.environ["PATH"], "HOME": str(home), "TERM": "xterm",
                     "PYTHONPATH": os.environ.get("PYTHONPATH", "")})  # it names the source under test
        finally:
            os.close(slave)
        self.shown = b""
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        with contextlib.suppress(OSError):  # every process that had the terminal ended
            while chunk := os.read(self.master, 4096):
                self.shown += chunk

    def type(self, keys: bytes) -> None:
        os.write(self.master, keys)

    def ended(self) -> str:
        until(lambda: self.proc.poll() is not None, "the process ended", observe=lambda: self.shown[-300:])
        self.reader.join(10)
        return self.shown.decode(errors="replace")


@pytest.fixture
def terminal(tmp_path) -> Iterator:
    made: list[Terminal] = []

    def start(code: str, *args: str) -> Terminal:
        made.append(Terminal(code, *args, home=tmp_path))
        return made[-1]

    yield start
    for t in made:
        t.proc.kill()
        t.proc.wait()
        t.reader.join(10)
        os.close(t.master)


def _program(path: Path, text: str) -> str:
    path.write_text(text)
    path.chmod(0o755)
    return str(path)


def _free(path: Path) -> bool:
    """No process holds the lock on `path`."""
    with path.open() as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


@pytest.mark.parametrize("how", ["run", "usage"])
def test_ctrl_c_stops_the_server_whatever_the_cli_does_to_terminals(tmp_path, terminal, how):
    (tmp_path / "work").mkdir()
    server = terminal(SERVER, _program(tmp_path / "claude", CLI.format(folder=tmp_path)), str(tmp_path), how)
    until(lambda: (tmp_path / how).exists(), "the CLI tried", observe=lambda: server.shown[-300:])
    assert not _free(tmp_path / "held")
    until(lambda: b"from the CLI" in server.shown, "the server shows what the CLI said", observe=lambda: server.shown[-300:])

    server.type(b"\x03")

    shown = server.ended()
    assert "\x1b[31m" not in shown  # the log shows plain text
    until(lambda: _free(tmp_path / "held"), "the CLI ended with the server")


def test_the_cli_leads_a_session_under_the_pid_that_moshpit_knows(tmp_path):
    """Also when the wrapper leads its group already, where setsid would go on under another pid. And with no setsid, as on
    macOS, the CLI still starts."""
    cli = _program(tmp_path / "cli", "#!/bin/sh\nread -r pid _ _ _ _ session _ </proc/$$/stat\necho $pid $session\n")
    wrapper = ["/bin/sh", stage_wrapper(tmp_path / "data")]
    env = {"MOSHPIT_CHILD_CLI": cli, "MOSHPIT_CHILD_KEEP": "PATH", "PATH": os.environ["PATH"]}

    def ids(argv: list[str], leads: bool) -> tuple[int, list[int]]:
        with subprocess.Popen(argv, env=env, start_new_session=leads, stdout=subprocess.PIPE, text=True) as proc:
            return proc.pid, [int(n) for n in proc.communicate(timeout=60)[0].split()]

    for leads in (False, True):
        pid, seen = ids(wrapper, leads)
        assert seen == [pid, pid], leads
    _, seen = ids(["bwrap", "--dev-bind", "/", "/", "--ro-bind", "/dev/null", "/usr/bin/setsid", *wrapper], False)
    assert len(seen) == 2


@pytest.mark.parametrize("call", TOOLS.values(), ids=TOOLS)
def test_a_forge_tool_and_a_push_have_no_terminal(tmp_path, terminal, call):
    (tmp_path / ".git").mkdir()
    _program(tmp_path / "git", PROBE)
    shown = terminal(f"{IN_TERMINAL}folder = sys.argv[1]\n{call}\nprint(r.stdout.split())", str(tmp_path)).ended()
    assert shown.strip() == "['looked']"


def _said(caplog, *lines: str) -> list[str]:
    """What the server's log shows for lines that the CLI writes to its error output."""
    given = []

    class Client:
        def __init__(self, options):
            given.append(options)

        async def connect(self):
            for line in lines:
                given[0].stderr(line)

        async def get_usage(self):
            return {}

        async def disconnect(self):
            pass

    with caplog.at_level(logging.INFO, logger="moshpit"):
        asyncio.run(ClaudeAdapter(Client).usage(None))
    return [r.getMessage() for r in caplog.records]


def test_what_the_cli_says_is_shown_as_plain_text(caplog):
    [shown] = _said(caplog, "no \x1b]0;login\x07 with sk-\x1b[0mant-FAKE0123456789abcdefghijklmnop\r")
    assert shown.isprintable() and "login" in shown and "FAKE0123456789" not in shown


def test_a_cli_that_says_very_much_does_not_fill_the_log(caplog):
    shown = _said(caplog, "x y " * 100_000, *(f"line {n}" for n in range(10_000)))
    assert max(map(len, shown)) < 1_000 and 2 < len(shown) < 200
    assert "line 0" in shown[1] and "not shown" in shown[-1]
