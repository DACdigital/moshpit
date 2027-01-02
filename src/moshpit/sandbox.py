"""The one runner for project commands: test, merge check, setup, acceptance, mobile check, deps and render.

Agents write the code these commands run, so nothing else in moshpit starts it. Every call site gives the runner its
command from moshpit's stored project config (or committed main), never from the worktree's project.yaml.
A guard test (tests/test_project_command_guard.py) fails when another module runs `shell=True` or a project command.
"""

import contextlib
import errno
import hashlib
import json
import logging
import os
import re
import select
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from moshpit import gitsafe, neutral, setup_guard
from moshpit.integrations import config as integrations_config
from moshpit.privacy import short_reason
from moshpit.safe_read import ReadError, make_dirs_under, read_text_safe

log = logging.getLogger(__name__)
BIND_REFUSED = "a bind source was refused (see the server log)"  # the detail can hold a path: it stays in the log
NO_BIND_FD = ("this bubblewrap cannot bind an open fd (--bind-fd, bubblewrap 0.8.0 or later): no project command "
              "runs without it")

DEFAULT_MAX_OUTPUT = 4_000_000  # bytes per stream
KINDS = ("test", "merge_check", "setup", "acceptance", "mobile", "deps", "render", "git")
NETWORK_KINDS = ("setup", "deps")  # package registries: the only commands that get any network
# A setup command shares this computer's network and is held by setup_guard's kernel rule to these ports. Package
# installs have no way out yet: they fail closed, and never fall back to the computer's network.
SETUP_PORTS = (53, 80, 443)
SETUP_LIMITS = "setup reaches only ports 53, 80 and 443"
NO_NETWORK = "sandboxed network not available yet"


def network_refusal() -> str | None:
    """Why a package install cannot run now (None once it can). A caller that would write anything before it (a venv)
    asks this first, so a refusal leaves nothing behind."""
    return NO_NETWORK


def setup_refusal() -> str | None:
    """The same for a setup command, for a caller that would write a worktree first."""
    ok, why = available()
    return why if not ok else setup_guard.refusal()


def _guarded(inner: list[str]) -> tuple[list[str], Path]:
    """`inner` started through the kernel rule, and the tree to bind for it. The Python is the base one of moshpit's
    own, never one a project can write, and it gets the rule as text: nothing of moshpit is bound."""
    base = Path(sys.base_prefix).resolve()
    python = base / "bin" / f"python{sys.version_info.major}.{sys.version_info.minor}"
    ports = ",".join(map(str, SETUP_PORTS))
    rule = read_text_safe(Path(setup_guard.__file__), follow_symlinks=True)  # a package file, may be linked
    return [str(python), "-I", "-c", rule, ports, *inner], base


@dataclass
class RunResult:
    returncode: int | None
    stdout: str = ""
    stderr: str = ""
    limit: str | None = None  # "timeout", "output" or "stopped" when moshpit killed the command, else None
    reason: str = ""          # the user-visible why of a limit or a refusal

    @property
    def output(self) -> str:
        return self.stdout + self.stderr

    @property
    def timed_out(self) -> bool:
        return self.limit == "timeout"

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and self.limit is None


def _kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass


def _term_descendants(root: int) -> None:
    """SIGTERM every process below `root` that is not bubblewrap itself (best effort, Linux /proc)."""
    parent: dict[int, int] = {}
    comm: dict[int, str] = {}
    for d in Path("/proc").iterdir():
        if not d.name.isdigit():
            continue
        try:
            with (d / "stat").open("rb") as f:  # /proc: a bounded kernel file, not a project file
                stat = f.read(4096).decode(errors="replace")
        except OSError:
            continue
        head, _, tail = stat.rpartition(")")  # "pid (comm) state ppid ..."; comm may hold spaces and brackets
        parent[int(d.name)], comm[int(d.name)] = int(tail.split()[1]), head.partition("(")[2]
    below, frontier = set(), {root}
    while frontier:
        frontier = {p for p, pp in parent.items() if pp in frontier and p not in below}
        below |= frontier
    for pid in below:
        if comm.get(pid) != "bwrap":
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass


class _Capture(threading.Thread):
    """Reads one pipe up to a byte cap. Over the cap it sets `over` and keeps draining without keeping."""

    def __init__(self, pipe, cap: int, over: threading.Event):
        super().__init__(daemon=True)
        self.pipe, self.cap, self.over, self.size = pipe, cap, over, 0
        self.buf: list[bytes] = []

    def run(self) -> None:
        try:
            for chunk in iter(lambda: self.pipe.read1(65536), b""):
                room = self.cap - self.size
                if room > 0:
                    self.buf.append(chunk[:room])
                    self.size += min(len(chunk), room)
                if len(chunk) > room:
                    self.over.set()
        except (OSError, ValueError):
            pass

    def text(self, encoding: str = "utf-8") -> str:
        return b"".join(self.buf).decode(encoding, errors="replace")


def _feed(proc: subprocess.Popen, data: bytes) -> None:
    try:
        assert proc.stdin is not None
        proc.stdin.write(data)
        proc.stdin.close()
    except (OSError, ValueError):  # the child exited first
        pass


_stop: ContextVar[threading.Event | None] = ContextVar("moshpit_stop_commands", default=None)


@contextmanager
def stoppable(stop: threading.Event) -> Iterator[None]:
    """Commands this thread runs inside are killed with their group, like at a timeout, once `stop` is set."""
    token = _stop.set(stop)
    try:
        yield
    finally:
        _stop.reset(token)


def stop_event() -> threading.Event | None:
    """The stop this thread runs under, for a wait that is not a command (a file lock)."""
    return _stop.get()


@contextmanager
def _interrupt_held() -> Iterator[list[bool]]:
    """Hold Ctrl-C back and raise it on the way out; the yielded list is non-empty once it came. Raised where it lands,
    it can fall inside `Thread.start`, where CPython turns it into a RuntimeError. Only the main thread gets it, and a
    handler other than Python's own (the server's, or an ignored signal) raises nothing and stays."""
    held: list[bool] = []  # a list, not an Event: a signal handler must take no lock
    if (threading.current_thread() is not threading.main_thread()
            or signal.getsignal(signal.SIGINT) is not signal.default_int_handler):
        yield held
        return
    signal.signal(signal.SIGINT, lambda signum, frame: held.append(True))
    try:
        yield held
    finally:
        signal.signal(signal.SIGINT, signal.default_int_handler)
        if held:
            raise KeyboardInterrupt


def run_host_group(argv: Sequence[str], *, cwd, env: Mapping[str, str], timeout: float, max_output: int,
                   input_data: bytes | None = None, pass_fds: Sequence[int] = (), encoding: str = "utf-8") -> RunResult:
    """A host process (no sandbox) in its own process group: killed with all its helpers at the timeout or at
    `max_output` bytes on a stream. For moshpit's own git and ssh runs (gitsafe) and the agent CLI's `--version`
    (workers/claude.py); `env` is used as given.
    `pass_fds`: the bind fds of a build_bwrap command that a child of `argv` starts."""
    return _run_group(argv, cwd=cwd, env=env, timeout=timeout, max_output=max_output, input_data=input_data,
                      pass_fds=pass_fds, encoding=encoding)


def _run_group(argv: Sequence[str], *, cwd, env: Mapping[str, str] | None, timeout: float, max_output: int,
               term_grace: float = 0, input_devnull: bool = True, pass_fds: Sequence[int] = (),
               input_data: bytes | None = None, encoding: str = "utf-8") -> RunResult:
    """Run `argv` in its own session and process group. At the timeout or output cap the whole group is killed.
    `pass_fds`: the bind fds of build_bwrap, inherited by `argv`; the caller closes its own. `input_data` is written to
    stdin, which is then closed (else stdin is /dev/null). The group is in its own session, so a terminal's Ctrl-C
    does not reach it: the group is killed here and then KeyboardInterrupt is raised."""
    with _interrupt_held() as interrupted:
        # A function of its own: its threads are freed when it returns, while the interrupt is still held. CPython only
        # prints an exception raised while it frees a thread.
        def held_run() -> RunResult:
            stdin = subprocess.PIPE if input_data is not None else subprocess.DEVNULL if input_devnull else None
            proc = subprocess.Popen(list(argv), cwd=cwd, env=None if env is None else dict(env), stdin=stdin,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                                    pass_fds=tuple(pass_fds))
            try:
                if input_data is not None:
                    threading.Thread(target=_feed, args=(proc, input_data), daemon=True).start()
                over = threading.Event()
                readers = [_Capture(proc.stdout, max_output, over), _Capture(proc.stderr, max_output, over)]
                for r in readers:
                    r.start()
                limit = None
                stop = _stop.get()
                waiter = threading.Thread(target=proc.wait, daemon=True)
                waiter.start()
                end = timeout
                step = 0.05
                waited = 0.0
                while waiter.is_alive():
                    waiter.join(step)
                    waited += step
                    if interrupted:
                        break
                    if over.is_set():
                        limit = "output"
                        break
                    if waited >= end:
                        limit = "timeout"
                        break
                    if stop is not None and stop.is_set():
                        limit = "stopped"
                        break
                if term_grace:  # SIGTERM first, so a process that can exit cleanly does
                    # Not to bwrap itself (it would die, and take the sandbox with it at once): to what runs below it.
                    _term_descendants(proc.pid)
                    try:
                        proc.wait(timeout=term_grace)
                    except subprocess.TimeoutExpired:
                        pass
            finally:
                _kill_group(proc.pid)  # at a limit, or to stop helpers the leader left behind (they would hold the pipes)
                proc.wait()
            for r in readers:
                r.join(2)  # a child that escaped the group may hold the pipe open: do not wait for it
            if limit is None and over.is_set():  # it exited between two polls: the cap was still crossed
                limit = "output"
            reason = {"timeout": f"timed out after {int(timeout)}s",
                      "output": f"output over {max_output} bytes", "stopped": "moshpit is stopping", None: ""}[limit]
            return RunResult(None if limit else proc.returncode, readers[0].text(encoding), readers[1].text(), limit, reason)

        return held_run()


# bubblewrap -----------------------------------------------------------------------------------------------------

# BASE_ENV is the same allow list as privacy.BASE_ENV, with the same refusal of credential-looking names. A project
# command also gets PROJECT_ENV. A name on neither list is never passed, whatever the process env holds.
BASE_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TERM")
PROJECT_ENV = ("VIRTUAL_ENV", "UV_CACHE_DIR", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME")
_SECRET_NAME = re.compile(r"^(SSH_AUTH_SOCK$|GIT_|GH_|GITHUB_|GITLAB_|AWS_|GOOGLE_|AZURE_|MOSHPIT_FORGE_)|(_TOKEN|_KEY)$",
                          re.ASCII)
# The one list of private home files, for the agent runs and the project commands (see private_home_paths).
HIDDEN_IN_CONFIG_HOME = ("gh", "glab-cli", "gcloud", "git/credentials")  # below ~/.config and $XDG_CONFIG_HOME
KEY_FILES = (".netrc", ".git-credentials", ".npmrc", ".pypirc")  # also left out of a copy of a commit (flow/snapshot)
HIDDEN_FOLDERS = (".ssh", ".aws", ".azure", ".kube", ".gnupg")  # also left out of a copy, as any part of a path
HIDDEN_IN_HOME = (*HIDDEN_FOLDERS, ".claude.json", *KEY_FILES, ".docker/config.json",
                  *(f".config/{n}" for n in HIDDEN_IN_CONFIG_HOME))
GH_FILES = ("hosts.yml", "config.yml")  # in $GH_CONFIG_DIR
# What no agent may see in any Claude config dir: the session store (full transcripts), the login file, .claude.json (MCP
# settings and env values) and its copies in backups, and the prompt
# history, pastes, file copies and debug logs: all hold secrets and client data. The one list, for the sandbox and the
# read-only gate. daemon, ide and ssh hold control keys and connection tokens; jobs and the entries after it hold
# conversation content, uploads, pushed settings, or the messages and notes of agents. The notes, settings and skills of a config
# dir are not on it.
HIDDEN_IN_CONFIG_DIR = ("projects", "todos", "sessions", ".credentials.json", "history.jsonl", "paste-cache",
                        "file-history", "debug", ".claude.json", "backups", "daemon", "ide", "ssh", "jobs",
                        "child-logs", "uploads", "image-cache", "feedback-bundles", "usage-data", "plans", "tasks",
                        "remote-settings.json", "teams", "agent-memory")
SYSTEM_RO = ("/usr", "/opt")  # and /etc, entry by entry
SYSTEM_LINKS = ("/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32")
DEFAULT_PATH = "/usr/local/bin:/usr/bin:/bin"

_protected: list[Path] = []  # moshpit data dirs: set once at start by the app (and by tests)
_seat_dbs: list[Path] = []   # moshpit databases, read at each call for the seats' config dirs


def probe_shell(argv: Sequence[str], *, env: Mapping[str, str], cwd: str, timeout: float = 10) -> str | None:
    """The stdout of moshpit's own shell running its own probe script (workers/claude.clean_shell), or None when it
    cannot run. workers/claude._install also runs its writer of a staged copy here, as a host process like the probe.
    Not for a project command. stdin is a socket, as under the agent CLI: bash then takes itself for a
    remote shell and reads ~/.bashrc unless it is told not to."""
    ours, theirs = socket.socketpair()
    with ours, theirs:
        ours.shutdown(socket.SHUT_WR)
        try:
            return subprocess.run(list(argv), env=dict(env), cwd=cwd, capture_output=True, text=True,
                                  timeout=timeout, stdin=theirs.fileno()).stdout
        except (OSError, subprocess.SubprocessError):
            return None


def protect(data_dir: Path | str, db_path: Path | str | None = None) -> None:
    """Register a moshpit data dir that no project command may see, and the database whose seats name config dirs."""
    p = Path(data_dir).resolve()
    if p not in _protected:
        _protected.append(p)
    if db_path is not None and Path(db_path).resolve() not in _seat_dbs:
        _seat_dbs.append(Path(db_path).resolve())


def names_and_targets(paths: Sequence[Path]) -> list[Path]:
    """Each path as named and, when a symlink leads elsewhere, resolved. A path that leads to /dev/null (a config file
    switched off) is left out: it holds nothing, and every command may need /dev/null."""
    out: dict[Path, None] = {}
    for p in paths:
        real = Path(os.path.realpath(p))
        if real != Path(os.devnull):
            out.update({Path(os.path.abspath(p)): None, real: None})
    return list(out)


def private_home_paths() -> list[Path]:
    """The operator's private home files: HIDDEN_IN_HOME, and the same tools' places below $XDG_CONFIG_HOME and at
    $GH_CONFIG_DIR when set (an empty or relative value is ignored), see names_and_targets. A $GH_CONFIG_DIR that is
    or holds HOME gives only its GH_FILES, or no project command could run. A symlink inside a listed folder is not
    followed: its target is not on the list."""
    home = Path.home()
    named = [home / h for h in HIDDEN_IN_HOME]
    config_home, gh = os.environ.get("XDG_CONFIG_HOME", ""), os.environ.get("GH_CONFIG_DIR", "")
    if os.path.isabs(config_home):
        named += [Path(config_home) / n for n in HIDDEN_IN_CONFIG_HOME]
    if os.path.isabs(gh):
        named += [Path(gh) / n for n in GH_FILES]
        if not Path(os.path.realpath(home)).is_relative_to(os.path.realpath(gh)):
            named.append(Path(gh))
    return names_and_targets(named)


def claude_config_dirs(seat_dirs: Sequence[object] = ()) -> list[Path]:
    """Every Claude config dir a run may use: ~/.claude, each seat's claude_config_dir and the server's
    CLAUDE_CONFIG_DIR. The one list of them. A value that is not a usable path is left out."""
    out = [Path.home() / ".claude"]
    for d in (*seat_dirs, os.environ.get("CLAUDE_CONFIG_DIR")):
        if isinstance(d, str) and d and "\0" not in d:
            p = Path(os.path.abspath(os.path.expanduser(d)))
            if p not in out:
                out.append(p)
    return out


def hidden_config_paths(seat_dirs: Sequence[object] = ()) -> list[Path]:
    """The HIDDEN_IN_CONFIG_DIR entries of every config dir, see names_and_targets."""
    return names_and_targets([cfg / name for cfg in claude_config_dirs(seat_dirs) for name in HIDDEN_IN_CONFIG_DIR])


def _seat_config_dirs() -> list[object]:
    """The claude_config_dir of every user in the registered databases (best effort: an unreadable database adds
    nothing, ~/.claude and CLAUDE_CONFIG_DIR stay hidden)."""
    out: list[object] = []
    for db_path in _seat_dbs:
        try:
            conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
            try:
                out += [r[0] for r in conn.execute("SELECT claude_config_dir FROM user")]
            finally:
                conn.close()
        except sqlite3.Error as e:
            log.warning("the seats' config dirs cannot be read: %s", type(e).__name__)
    return out


def project_env(extra: Mapping[str, str] | None, home: str, path: str,
                base: Mapping[str, str] | None = None, kind: str = "") -> dict[str, str]:
    """The env of a project command, built from scratch: the names of BASE_ENV and PROJECT_ENV that the process env
    has (BASE_ENV only for a render: Chrome needs no venv or tool dirs), HOME and TMPDIR of the sandbox, and the
    site's own `extra` variables (a credential-looking name is refused)."""
    for name in extra or ():
        if _SECRET_NAME.search(name):
            raise ValueError(f"{name} cannot be passed to a project command")
    src = os.environ if base is None else base
    names = BASE_ENV if kind == "render" else (*BASE_ENV, *PROJECT_ENV)
    env = {k: src[k] for k in names if k in src}
    env.update(HOME=home, TMPDIR="/tmp", PATH=path)
    env.update(extra or {})
    return env


_probe: dict[str, str | None] = {}
# bwrap's words when it could not get or set up its user namespace
_NO_NAMESPACE = re.compile(r"namespace|uid map|gid map|setgroups|RTM_NEW")


def available() -> tuple[bool, str]:
    """(True, "") when bubblewrap can start a sandbox here, else (False, why). The probe result is kept."""
    exe = shutil.which("bwrap")
    if not exe:
        return False, "bubblewrap (bwrap) is not installed: no project command runs without it"
    exe = os.path.abspath(exe)  # found through a relative PATH entry too: the probe starts in another folder
    if exe not in _probe:
        try:
            here = neutral.folder()
        except neutral.Refused as e:
            return False, e.reason
        r = subprocess.run([exe, "--ro-bind", "/", "/", "--unshare-pid", "--unshare-net", "--die-with-parent", "true"],
                           capture_output=True, text=True, cwd=here,
                           stdin=subprocess.DEVNULL, timeout=20)
        # the reason first, and short: a run error is cut at 200 characters
        said = ("The system does not let bwrap make a user namespace" if _NO_NAMESPACE.search(r.stderr)
                else "bwrap cannot start a sandbox here")
        _probe[exe] = None if r.returncode == 0 else (
            f"{short_reason(r.stderr)[:80] or 'bwrap gave no reason'}. {said}: see README, Linux sandbox, then restart moshpit")
        if _probe[exe] is None:  # every source but the system dirs is bound by fd: a bwrap without it runs nothing
            fd = os.open("/usr", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                r = subprocess.run([exe, "--ro-bind", "/", "/", "--ro-bind-fd", str(fd), "/usr", "--unshare-pid",
                                    "--unshare-net", "--die-with-parent", "true"], capture_output=True, text=True,
                                   stdin=subprocess.DEVNULL, timeout=20, pass_fds=(fd,), cwd=here)
            finally:
                os.close(fd)
            _probe[exe] = None if r.returncode == 0 else NO_BIND_FD
    why = _probe[exe]
    return (True, "") if why is None else (False, why)


def nested_available() -> tuple[bool, str]:
    """(True, "") when a sandbox can be made inside a bubblewrap sandbox here, else (False, why). Agent commands need
    it: the CLI runs each one that way. One harmless command, with the CLI's namespace flags; the result is kept."""
    bwrap, unshare = shutil.which("bwrap"), shutil.which("unshare")
    if sys.platform != "linux" or not bwrap or not unshare:
        return True, ""  # nothing to check with; a missing bwrap has its own refusal
    key = f"nested {bwrap}"
    if key not in _probe:
        bwrap, unshare = os.path.abspath(bwrap), os.path.abspath(unshare)
        try:
            here = neutral.folder()
        except neutral.Refused as e:
            return False, e.reason
        kept = ["--cap-add", "CAP_SETFCAP"] if os.geteuid() == 0 else []  # as the CLI does, to map root again
        r = subprocess.run([bwrap, "--new-session", "--die-with-parent", "--unshare-user", "--unshare-net",
                            "--unshare-pid", "--cap-drop", "ALL", *kept, "--ro-bind", "/", "/", "--dev", "/dev", "--proc",
                            "/proc", "--", unshare, "--user", "--map-root-user", "--mount", "--pid", "--fork", "true"],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=20, cwd=here)
        _probe[key] = None if r.returncode == 0 else short_reason(r.stderr)
    why = _probe[key]
    return (True, "") if why is None else (False, why)


def _inside(p: Path, roots: Sequence[Path]) -> bool:
    return any(p == r or p.is_relative_to(r) for r in roots)


class BindRefused(ValueError):
    """A bind source the sandbox must not bind: a symlink, HOME, the root, or a tree that is or holds a secret."""


class SecretsUnknown(BindRefused):
    """A file to hide cannot be told. `message` is moshpit's own text: it names the config file or key, never a
    value."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _unsafe_source(p: Path, home: Path, secrets: Sequence[Path], *, holds_secret: bool = False,
                   inside_secret: bool = False) -> str | None:
    """Why the resolved tree `p` must not be bound, or None. HOME, the root and a tree above HOME are never bound.
    `holds_secret` also refuses a tree that holds a secret (a read-only bind skips it); a read-write bind and the git
    dirs keep such a tree, since the secret inside is masked. `inside_secret` refuses a tree inside a secret (the mask
    covers a secret inside a bound tree, not a tree inside a secret)."""
    if p == Path("/") or p == home or home.is_relative_to(p):
        return "is HOME or the root"
    if holds_secret and any(s.is_relative_to(p) for s in secrets):
        return "holds a secret"
    if inside_secret and _inside(p, secrets):
        return "is inside a secret"
    return None


def _open_nofollow(path: str) -> int | None:
    """An O_PATH fd of the absolute, normalized `path`, opened one part at a time from / with O_NOFOLLOW: a symlink
    in any part is refused, and the fd is the dir or file that was there at the open, whatever is swapped in later.
    None when a part does not exist."""
    if not path.startswith("/") or path != os.path.normpath(path):
        raise BindRefused(f"{path}: a bind source must be an absolute path without . or ..")
    fd = os.open("/", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in [x for x in path.split("/") if x]:
            try:
                nxt = os.open(part, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            except FileNotFoundError:
                os.close(fd)
                return None
            except OSError as e:
                raise BindRefused(f"{path}: cannot be opened ({errno.errorcode.get(e.errno or 0, 'error')})") from None
            os.close(fd)
            fd = nxt
            if stat.S_ISLNK(os.fstat(fd).st_mode):
                raise BindRefused(f"{path}: a bind source must have no symlink in its path ({part} is one)")
        if os.readlink(f"/proc/self/fd/{fd}") != path:
            raise BindRefused(f"{path}: moved while it was opened")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read_small(fd: int, cap: int = 4096) -> str:
    """The text of the regular file open (O_PATH) on `fd`, up to `cap` bytes."""
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise BindRefused("not a regular file")
    rfd = os.open(f"/proc/self/fd/{fd}", os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        return os.read(rfd, cap).decode(errors="replace")
    finally:
        os.close(rfd)


def _git_dirs(cwd: str, dot_git_fd: int, repo: Path | str | None) -> tuple[str, str] | None:
    """(git dir, common dir) of the worktree `cwd`, whose `.git` file is open on `dot_git_fd`; None when the file names
    no git dir. The file is the agent's, so what it names is only checked, never trusted: it must be, by identity
    (device and inode), the git dir the project repo `repo` records for `cwd` (gitsafe.registered_gitdir: the repo's
    own `.git`, or the `worktrees/<id>` whose `gitdir` file points back at `cwd`). Another repo, another worktree's
    git dir, a repo at HOME: all refused. The returned dirs come from the repo, not from the file. The whole common dir
    (objects, refs, config, and the worktree's own git dir inside it) is bound read-only, and so is the `.git` file:
    nothing of git is writable, so a test command cannot change what moshpit's later host-side git calls use. The main
    checkout's working files stay hidden."""
    try:
        line = _read_small(dot_git_fd).strip()
    except (OSError, BindRefused):
        raise BindRefused(f"{cwd}/.git: unreadable") from None
    if not line.startswith("gitdir:"):
        return None
    if repo is None:
        raise BindRefused(f"{cwd}/.git names a git dir, and no project repo was given to check it against")
    try:
        want = gitsafe.registered_gitdir(repo, cwd)
        want_st = os.lstat(want)  # a link there is its own inode: it never matches the no-follow open below
    except (OSError, ValueError):
        raise BindRefused(f"{cwd} is not a worktree that the project repo {repo} lists") from None
    gitdir = os.path.normpath(os.path.join(cwd, line.split(":", 1)[1].strip()))
    fd = _open_nofollow(gitdir)
    if fd is None:
        raise BindRefused(f"{cwd}/.git names {gitdir}, which does not exist")
    try:
        st = os.fstat(fd)
    finally:
        os.close(fd)
    if (st.st_dev, st.st_ino) != (want_st.st_dev, want_st.st_ino):
        raise BindRefused(f"{cwd}/.git names {gitdir}, not the git dir {repo} records for this worktree")
    return str(want), str(Path(repo).resolve() / ".git")


def borrowed_objects(cwd: Path | str, repo: Path | str | None) -> str | None:
    """The project's `objects` folder, when `cwd` is a task folder with its own `.git`: a folder inside the project that
    the project does not list as a worktree. Read from the project, never from the folder. BindRefused for a link on
    the way to `objects`."""
    if repo is None:
        return None
    root, here = Path(repo).resolve(), Path(cwd).resolve()
    objects = root / ".git" / "objects"
    if here == root or not here.is_relative_to(root) or not objects.is_dir():
        return None
    try:
        gitsafe.registered_gitdir(root, here)
    except ValueError:
        if os.path.realpath(objects) != str(objects):
            raise BindRefused("the project's objects folder is reached through a link") from None
        return str(objects)
    return None


def borrowed_lfs(objects: str) -> str | None:
    """The project's LFS files, beside the `objects` folder a task folder borrows: git-lfs looks for them there. None
    when the project has none. BindRefused for a link on the way."""
    lfs = os.path.join(os.path.dirname(objects), "lfs", "objects")
    if not os.path.isdir(lfs):
        return None
    if os.path.realpath(lfs) != lfs:
        raise BindRefused("the project's LFS folder is reached through a link")
    return lfs


def secret_paths(data_dir: Path | None, extra: Sequence[Path | str] = (),
                 config_paths: Sequence[Path] | None = None, *, roots: Sequence[Path | str] = ()) -> list[Path]:
    """Everything no project command may see: the data dirs (database, mcp.token, forge tokens,
    read-programs.json), every project's push key named in integrations.yaml, the operator's private home files, and
    the private entries of every Claude config dir."""
    if config_paths is None:
        config_paths = hidden_config_paths(_seat_config_dirs())
    out = private_home_paths() + list(config_paths)
    dirs = [Path(d).resolve() for d in ([data_dir] if data_dir else [])] + list(_protected)
    for d in dirs:
        out.append(d)
        out.extend(_push_keys(d, roots))
    out.extend(Path(p) for p in extra)
    seen, res = set(), []
    for p in out:
        try:
            rp = p.expanduser().resolve()
        except (OSError, RuntimeError):  # RuntimeError: a symlink loop; its name stays on the list
            rp = p.expanduser()
        for q in {p.expanduser(), rp}:
            if q not in seen:
                seen.add(q)
                res.append(q)
    return res


def _push_keys(data_dir: Path, roots: Sequence[Path | str] = ()) -> list[Path]:
    """The `push.key` files of integrations.yaml. SecretsUnknown when one cannot be told: nothing may start then."""
    try:
        keys = integrations_config.push_keys(data_dir)
        projects = _project_repos() if any(not file.is_absolute() for _, file in keys) else []
        return [place for pid, file in keys for place in key_places(data_dir, pid, file, projects, roots)]
    except integrations_config.ConfigError as e:
        raise SecretsUnknown(keys_unknown(e)) from None


def keys_unknown(problem: integrations_config.ConfigError) -> str:
    """The whole message for a key that cannot be told."""
    what = "this entry is corrected or removed" if problem.entry else "the file is corrected"
    return f"{problem.message}. No project starts runs or commands until {what}."


def key_places(data_dir: Path, pid: str, file: Path, projects: Sequence[tuple[str, str]],
               roots: Sequence[Path | str] = ()) -> list[Path]:
    """The files `push.key` can mean, resolved. A relative path is no working setting (the push refuses it), but it is
    hidden at every place it could be read from: moshpit's folders, the project, its mirror and the trees of this
    command. Only files are taken, so that `.` does not hide a tree. ConfigError when a place cannot be looked at: no
    text of the system's error goes on, it holds the value."""
    try:
        if file.is_absolute():
            return [_looked_at(file)[0]]
        bases = [Path.cwd(), data_dir, Path.home(), data_dir / "mirrors" / f"{pid}.git",
                 *(Path(repo) for project, repo in projects if project == pid), *(Path(r) for r in roots)]
        found = [_looked_at(base / file) for base in bases]
        return [place for place, mode in found if mode is not None and stat.S_ISREG(mode)]
    except (OSError, RuntimeError, ValueError):
        raise integrations_config.ConfigError(
            f"{integrations_config.FILE}: {pid}.push.key is a path that moshpit cannot look at", entry=True) from None


def _looked_at(path: Path) -> tuple[Path, int | None]:
    """`path` resolved, and its mode; None when nothing is there. Raises for every other reason."""
    try:
        mode = os.stat(path).st_mode
    except (FileNotFoundError, NotADirectoryError):
        mode = None
    return path.resolve(), mode


def _project_repos() -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for db_path in list(_seat_dbs):
        try:
            with contextlib.closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5)) as c:
                out += c.execute("SELECT id, repo_path FROM project").fetchall()
        except sqlite3.Error:
            continue
    return out


def build_bwrap(inner: Sequence[str], *, cwd: Path, kind: str, env: Mapping[str, str] | None = None,
                data_dir: Path | None = None, hide: Sequence[Path | str] = (), ro: Sequence[Path | str] = (),
                rw: Sequence[Path | str] = (), cwd_rw: bool = True, fds: list[int],
                repo: Path | str | None = None, own_network: bool = True, keep_ro: Sequence[str] = ()) -> list[str]:
    """The bwrap command line. Read-only system dirs, the worktree read-write, a private /tmp, HOME and /proc, and
    nothing else: the hidden paths are masked even when they sit inside a bound tree. `repo` is the project's main
    checkout: a worktree's `.git` file is accepted only when it names the git dir `repo` records for it (else
    BindRefused); with no `repo`, a `.git` file that names a git dir is refused.

    Only the fixed system dirs are bound by path. Every other source (BIND_SOURCES) is opened here with no symlink
    in its path, checked on that open fd, and bound by the fd (--bind-fd, --ro-bind-fd): an agent that swaps a source
    for a symlink after the check still gets the dir that was checked. The fds are appended to `fds`: the caller
    passes them to bwrap and closes them after the spawn (on an error here they are closed already).
    `own_network=False`: the sandbox stays in the network of the process that starts it (see run_beside).
    `keep_ro`: folders of the working dir that stay read-only in it, made when missing."""
    start = len(fds)
    try:
        return _build_bwrap(inner, cwd=cwd, kind=kind, env=env, data_dir=data_dir, hide=hide, ro=ro, rw=rw,
                            cwd_rw=cwd_rw, fds=fds, repo=repo, own_network=own_network,
                            keep_ro=keep_ro)
    except BaseException:
        for fd in fds[start:]:
            os.close(fd)
        del fds[start:]
        raise


# Every source build_bwrap binds by an open fd. Each `bind_fd` call there names one, and tests/test_bind_sources.py has
# a row per source: a new bind source without a row fails that test.
BIND_SOURCES = ("cwd", ".git", "git common dir", "ro", "rw", "PATH dir", "toolchain", ".claude")
_SYSTEM_SOURCES = (*SYSTEM_RO, "/etc", *SYSTEM_LINKS, "/dev/null")


def _bind_system(a: list[str], src: str, dest: str) -> None:
    """The one path bind: a fixed system path, read-only (no agent writes there)."""
    if not _inside(Path(src), [Path(s) for s in _SYSTEM_SOURCES]):
        raise BindRefused(f"{src}: not a fixed system path")
    a.extend(["--ro-bind", src, dest])


def _ids(paths: Sequence[Path]) -> set[tuple[int, int]]:
    out = set()
    for p in paths:
        try:
            st = os.stat(p)
        except OSError:
            continue
        out.add((st.st_dev, st.st_ino))
    return out


def _build_bwrap(inner: Sequence[str], *, cwd: Path, kind: str, env: Mapping[str, str] | None,
                 data_dir: Path | None, hide: Sequence[Path | str], ro: Sequence[Path | str],
                 rw: Sequence[Path | str], cwd_rw: bool, fds: list[int], repo: Path | str | None,
                 own_network: bool, keep_ro: Sequence[str] = ()) -> list[str]:
    exe = os.path.abspath(found) if (found := shutil.which("bwrap")) else "bwrap"  # as `available` asks it
    home = Path.home()
    config_paths = hidden_config_paths(_seat_config_dirs())  # one database read per command
    secrets = secret_paths(data_dir, hide, config_paths, roots=[r for r in (cwd, repo) if r])
    hidden_home = private_home_paths() + config_paths
    never = _ids([Path("/"), home, *secrets])  # the same dirs by identity: a bind mount or a moved dir is no way round
    closed = names_and_targets([Path(h) for h in hide])  # the caller's own: nothing is bound inside one
    a = [exe, "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-cgroup-try", "--die-with-parent",
         "--new-session", "--cap-drop", "ALL", "--clearenv"]
    if own_network:
        a.append("--unshare-net")  # a new network namespace: its own loopback, no host network at all
    roots: list[Path] = []     # every tree bound so far
    ro_roots: list[Path] = []  # the read-only ones: a read-only bind inside one of them adds nothing

    def agent_path(raw: Path | str) -> str:
        """A path an agent can influence, as it is: no resolve (a symlink in it is refused at the open), no `..`."""
        s = os.fspath(raw)
        if ".." in Path(s).parts:
            raise BindRefused(f"{s}: a bind source must not hold ..")
        return os.path.abspath(s)

    def bind_fd(path: str, *, source: str, writable: bool, refuse: bool, holds_secret: bool = False,
                inside_secret: bool = False, opened: int | None = None) -> bool:
        """Open `path` (_open_nofollow), check the open dir and bind it by fd. `refuse`: an unsafe source is an error
        (else it is skipped). `opened`: `path` is open already on this fd (its owner closes it on an error). False
        when nothing was bound (missing or skipped)."""
        if source not in BIND_SOURCES:
            raise BindRefused(f"{path}: {source} is not a known bind source")
        p = Path(path)
        # A tree the caller named: it asked for both, so nothing is started. PATH and toolchain folders in a hidden
        # path are left out as any secret is.
        if (refuse or source == "ro") and _inside(p, closed):
            raise BindRefused(f"{path}: a {source} bind source is inside a hidden path")
        if not writable and _inside(p, ro_roots) and opened is None:
            return True
        if source == "ro" and any(c.is_relative_to(p) for c in closed):  # it would be left out without a word
            raise BindRefused(f"{path}: a {source} bind source holds a hidden path")
        fd = _open_nofollow(path) if opened is None else opened
        if fd is None:
            return False
        st = os.fstat(fd)
        why = _unsafe_source(p, home, secrets, holds_secret=holds_secret, inside_secret=inside_secret)
        if why is None and (st.st_dev, st.st_ino) in never:
            why = "is HOME, the root or a secret"
        if why is None and _inside(p, hidden_home):
            why = "is inside a secret"
        if why:
            if opened is None:
                os.close(fd)
            if refuse:
                raise BindRefused(f"{path}: a {source} bind source {why}")
            return False
        if opened is None:
            fds.append(fd)
        a.extend(["--bind-fd" if writable else "--ro-bind-fd", str(fd), path])
        roots.append(p)
        if not writable:
            ro_roots.append(p)
        return True

    cwd_s = agent_path(cwd)
    cwd = Path(cwd_s)
    if _unsafe_source(cwd, home, secrets) or _inside(cwd, hidden_home):
        raise BindRefused(f"{cwd}: the working dir is HOME, the root or inside a secret")
    for d in SYSTEM_RO:
        if Path(d).exists():
            _bind_system(a, d, d)
            roots.append(Path(d))
            ro_roots.append(Path(d))
    # /etc entry by entry, without resolv.conf (a symlink into /run on many hosts): no network, no resolver.
    a.extend(["--tmpfs", "/etc"])
    for name in sorted(os.listdir("/etc")):
        ep = Path("/etc") / name
        if name == "resolv.conf" or _inside(ep, secrets):
            continue
        if ep.is_symlink():
            a.extend(["--symlink", os.readlink(ep), str(ep)])
        else:
            _bind_system(a, str(ep), str(ep))
            roots.append(ep)  # bound: a hidden path inside it is masked below
    if kind == "setup" and not own_network:  # the resolver's text only: /run, where it often lives, stays hidden
        with tempfile.TemporaryFile() as text, contextlib.suppress(OSError):
            text.write(Path("/etc/resolv.conf").read_bytes())
            text.seek(0)
            fds.append(fd := os.dup(text.fileno()))
            a.extend(["--ro-bind-data", str(fd), "/etc/resolv.conf"])
    for link in SYSTEM_LINKS:
        lp = Path(link)
        if lp.is_symlink():
            a.extend(["--symlink", os.readlink(link), link])
        elif lp.exists():
            _bind_system(a, link, link)
            roots.append(lp)
            ro_roots.append(lp)
    a.extend(["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", str(home)])
    # The worktree's `.git`: a dir (a plain clone) or a file that names the git dir. Opened like every source: a
    # symlinked `.git` (`ln -s ../home .git`) is refused.
    dot_git = os.path.join(cwd_s, ".git")
    dot_git_fd = _open_nofollow(dot_git)
    if dot_git_fd is not None:
        fds.append(dot_git_fd)  # closed with the others; bound below
    git = None
    if dot_git_fd is not None and stat.S_ISREG(os.fstat(dot_git_fd).st_mode):
        git = _git_dirs(cwd_s, dot_git_fd, repo)
    # The main checkout: its files are not bound, so a PATH dir inside it (outside this worktree) is not either.
    checkouts = [Path(git[1]).parent] if git and Path(git[1]).name == ".git" else []
    borrowed = borrowed_objects(cwd, repo)  # an own `.git` borrows these; the rest of the project stays hidden
    if borrowed:
        checkouts = [Path(borrowed).parents[1]]
    visible_path = []
    for d in os.environ.get("PATH", DEFAULT_PATH).split(":"):
        if not d.startswith("/"):
            continue  # empty and relative entries mean "the directory moshpit happens to be in": never bound
        p = Path(d)
        if not p.is_dir():
            continue
        rp = p.resolve()  # the operator's PATH: a symlink is judged by where it leads, and that is bound (by fd)
        if _in_tool_config(rp):
            continue
        if rp in (home, Path("/")) or _inside(rp, secrets) or any(s.is_relative_to(rp) for s in secrets if rp != s):
            continue
        if any(_inside(rp, [c]) for c in checkouts) and not _inside(rp, [cwd]):
            continue
        if not _inside(rp, roots) and not _inside(rp, [cwd]):
            if not bind_fd(str(rp), source="PATH dir", writable=False, refuse=False, holds_secret=True,
                           inside_secret=True):
                continue
        visible_path.append(str(rp))  # where it is bound: a link on the way there does not exist in the sandbox
    for tree in toolchain_ro():  # moshpit's own list; uv may link its pythons: judged by where they lead
        try:
            rp = Path(tree).resolve()
        except RuntimeError:  # a link loop: the tool is missing
            continue
        if _inside(rp, checkouts):
            continue
        bind_fd(str(rp), source="toolchain", writable=False, refuse=False, holds_secret=True,
                inside_secret=True)
    for ro_tree in ro:  # a read-only tree that is HOME, a secret, holds one or is inside a HOME secret is skipped; a
        # symlink in its path is refused. A tree the operator keeps under the data dir (a repo there) is bound.
        bind_fd(agent_path(ro_tree), source="ro", writable=False, refuse=False, holds_secret=True)
    if git:  # from the `.git` file, which an agent wrote: HOME, the root, a secret or the data dir itself, and a tree
        # inside a HOME secret, are refused. A repo the operator keeps under the data dir is bound, as its worktree is.
        bind_fd(git[1], source="git common dir", writable=False, refuse=True)
    if borrowed:
        bind_fd(borrowed, source="git common dir", writable=False, refuse=True)
    bind_fd(cwd_s, source="cwd", writable=cwd_rw, refuse=True)
    for rw_tree in rw:
        bind_fd(agent_path(rw_tree), source="rw", writable=True, refuse=True, inside_secret=True)
    # The worktree's `.git` (a file, or a whole dir in a plain clone) is read-only over the worktree: it names the git
    # dir and config of every later git call on this worktree. Bound from the fd it was read from.
    if dot_git_fd is not None:
        bind_fd(dot_git, source=".git", writable=False, refuse=True, opened=dot_git_fd)
    for name in keep_ro:
        try:
            make_dirs_under(cwd_s, (name,))  # follows no link; a link or a file in the way raises
        except (ReadError, OSError):
            raise BindRefused(f"{os.path.join(cwd_s, name)}: not a folder that can be kept read-only") from None
        bind_fd(os.path.join(cwd_s, name), source=".claude", writable=False, refuse=True)
    for s in secrets:  # a hidden path inside a bound tree is covered; one outside is not mounted at all
        if Path(os.path.realpath(s)) != s:
            continue  # bwrap cannot mount on or through a link; the resolved path is in `secrets` too and is masked
        if s.exists() and _inside(s, roots) and not cwd.is_relative_to(s):
            if s.is_dir():
                a.extend(["--tmpfs", str(s)])
            else:
                _bind_system(a, "/dev/null", str(s))
    a.extend(["--chdir", cwd_s])
    for k, v in project_env(env, str(home), ":".join(visible_path) or DEFAULT_PATH, kind=kind).items():
        a.extend(["--setenv", k, v])
    a.append("--")
    a.extend(inner)
    return a


_NODE_VERSION = re.compile(r"v?\d+(\.\d+)+", re.ASCII)


def _in_tool_config(p: Path) -> bool:
    """Agent and tool config, also where a linked config folder leads: never a tool folder for a command."""
    return _inside(p, names_and_targets([Path.home() / ".claude", Path.home() / ".config"]))


def toolchain_ro() -> list[Path]:
    """The one list of tool paths for every sandbox, read-only, besides the system dirs: the python builds that uv
    manages (a project's .venv/bin/python links into them), the Playwright browsers, `uv` and `uvx` as single files
    (their folder can hold anything), and the active node: `bin` and `lib` (npm) of its version folder. A folder that
    is not named after a version can hold other things too: of it only the file `bin/node` and `lib/node_modules` are
    listed, when npm is there and the folder is not HOME or above it. A `lib` or `node_modules` that is a link is left out, and so
    is a tool under agent or tool config.
    The names are fixed; only the operator's PATH says where uv and node are. Other caches and tools are the call
    site's own `ro`."""
    home = Path.home()
    out = [home / ".local/share/uv/python", home / ".cache/ms-playwright"]
    # An empty or relative entry means "the folder moshpit happens to be in": never a tool folder.
    path = ":".join(d for d in os.environ.get("PATH", DEFAULT_PATH).split(":") if d.startswith("/"))
    found = {name: Path(exe).resolve() for name in ("uv", "uvx", "node") if (exe := shutil.which(name, path=path))}
    found = {name: exe for name, exe in found.items() if not _in_tool_config(exe)}
    node = found.pop("node", None)
    out.extend(found.values())
    if not node or node.parent.name != "bin":
        return out
    install = node.parent.parent
    lib = install / "lib"
    modules = lib / "node_modules"
    if _NODE_VERSION.fullmatch(install.name):
        out.append(node.parent)
        if not lib.is_symlink():
            out.append(lib)
    elif not (home.resolve().is_relative_to(install) or lib.is_symlink() or modules.is_symlink()) and (
            modules / "npm").is_dir():
        out += [node, modules]
    return out


def run_read_paths(workdir: str, own: Sequence[str], deny: Sequence[str], repo: str | None = None) -> list[str]:
    """What the Bash of an agent run may read; the rest of the disk is hidden from it: the system dirs, the run's
    `workdir` and `own` folders, and the tools of `toolchain_ro`. Links are followed first. BindRefused when the
    workdir or an own folder is HOME, the root, above HOME, or in a `deny` path. A tool like that is left out, and so
    is one inside the main checkout `repo`."""
    home, closed = Path(os.path.realpath(Path.home())), names_and_targets([Path(d) for d in deny])
    out = [d for d in (*SYSTEM_RO, "/etc", *SYSTEM_LINKS) if os.path.exists(d)]
    for d in (workdir, *own):
        real = Path(os.path.realpath(d))
        if why := _unsafe_source(real, home, closed, inside_secret=True):
            raise BindRefused(f"a folder of the run {why}")
        out.append(str(real))
    for tool in toolchain_ro():
        real = Path(os.path.realpath(tool))
        if not _unsafe_source(real, home, closed, inside_secret=True) and not (
                repo and _inside(real, [Path(os.path.realpath(repo))])):
            out.append(str(real))
    return out


MAX_LINKS = 40  # as Linux does in one lookup


def steps_to(path: Path) -> list[Path]:
    """Every folder, link and file that a lookup of the absolute `path` passes, in order; the last one is the real path.
    Whoever can write in one of them can change what `path` leads to. ValueError for a link loop."""
    out, at, links = [], Path("/"), 0
    todo = list(reversed(path.parts[1:]))
    while todo:
        part = todo.pop()
        at = at.parent if part == ".." else at / part
        out.append(at)
        if at.is_symlink():
            links += 1
            if links > MAX_LINKS:
                raise ValueError("too many links")
            target = Path(os.readlink(at))
            todo += reversed(target.parts[1:] if target.is_absolute() else target.parts)
            at = Path("/") if target.is_absolute() else at.parent
    return [*out, at]


def operator_read_paths(paths: Sequence[str], deny: Sequence[str], repo: str | None = None) -> list[str]:
    """The operator's extra read paths for the Bash of an agent run. BindRefused when one is HOME, the root, above HOME or
    in a `deny` path, or is in or around the main checkout `repo`: that would open other tasks. Also when one is a link
    or passes through one: whoever can change the link would choose what is opened."""
    home, closed = Path(os.path.realpath(Path.home())), names_and_targets([Path(d) for d in deny])
    checkout = Path(os.path.realpath(repo)) if repo else None
    out = [Path(os.path.realpath(p)) for p in paths]
    for named, p in zip(paths, out, strict=True):
        if os.path.normpath(named) != str(p):
            raise BindRefused("an extra read path is a link or passes through one")
        if why := _unsafe_source(p, home, closed, inside_secret=True):
            raise BindRefused(f"an extra read path {why}")
        if checkout and (p.is_relative_to(checkout) or checkout.is_relative_to(p)):
            raise BindRefused("an extra read path is in or around the main checkout")
    return [str(p) for p in out]


def _npm_links(root: str, modules: str, closed: Sequence[Path]) -> str | None:
    """A folder under `root` with the links `npm` and `npx` into the npm of `modules`, one for each Node install.
    `root` is moshpit's own: no run can write it, because it is on the PATH of the CLI too, which is not sandboxed.
    None when the run could not read the folder, or it cannot be had as a folder of this user alone."""
    folder = os.path.join(root, hashlib.sha256(os.fsencode(modules)).hexdigest()[:16])
    if _inside(Path(folder), closed):
        return None
    try:
        for d in (root, folder):
            with contextlib.suppress(FileExistsError):
                os.mkdir(d, 0o700)
            if os.lstat(d).st_mode != stat.S_IFDIR | 0o700:  # a real folder, for this user alone
                return None
        for name in ("npm", "npx"):
            new = os.path.join(folder, f".{name}.{uuid.uuid4().hex}")  # renamed over an old link in one step
            os.symlink(os.path.join(modules, "npm", "bin", f"{name}-cli.js"), new)
            try:
                os.replace(new, os.path.join(folder, name))
            except OSError:
                os.unlink(new)
                raise
    except OSError:
        return None
    return folder


def run_path(path: str, readable: Sequence[str], deny: Sequence[str], repo: str | None = None,
             links: str | None = None) -> tuple[str, list[str]]:
    """The PATH for the Bash of an agent run, and what else to open with it: link names and the folder of npm links.
    A tool is opened where it really is, and a link on the way there does not exist in the sandbox: so each entry is
    its real folder, and the real folder of node comes before the one node was found in. `uv`, `uvx` and `socat` may be
    links to a file with another name: their own name is opened too (it shows only that file), unless it is in a `deny`
    path or the main checkout `repo`. A node listed as a file has no `npm` beside it in the sandbox, and a link opened
    by name is a plain file there, which npm cannot start from: so real links to npm are made in a folder under
    `links`, which is opened and on the PATH."""
    closed = names_and_targets([Path(d) for d in deny]) + ([Path(os.path.realpath(repo))] if repo else [])
    entries = [os.path.realpath(d) if d.startswith("/") else d for d in path.split(":")]
    found = {name: exe for name in ("node", "uv", "uvx", "socat")
             if (exe := shutil.which(name, path=":".join(d for d in entries if d.startswith("/"))))}
    made = None
    if node := found.pop("node", None):
        real = os.path.realpath(node)
        folder, at = os.path.dirname(real), entries.index(os.path.dirname(node))
        if folder in readable:
            entries.insert(at, folder)
        elif real in readable:  # only node itself is open there
            modules = os.path.join(os.path.dirname(folder), "lib", "node_modules")
            made = _npm_links(links, modules, closed) if links and modules in readable else None
            entries[at:at] = [p for p in (made, folder) if p]
    names = [exe for exe in found.values() if os.path.islink(exe) and os.path.realpath(exe) in readable
             and not _inside(Path(exe), closed)]
    return ":".join(entries), [*names, made] if made else names


def python_runtime() -> list[Path]:
    """Read-only trees a python child of moshpit needs inside the sandbox: its venv, the base python, and the dir
    that holds the moshpit package (the source tree of an editable install). moshpit's own, so resolved here: the
    runner refuses a `ro` tree with a symlink in its path."""
    import moshpit
    return [Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve(), Path(moshpit.__file__).resolve().parent.parent]


def _argv(cmd: Sequence[str]) -> list[str]:
    """A command line as text never reaches a shell by mistake: only a list runs."""
    if isinstance(cmd, (str, bytes)):
        raise TypeError("a command is a list of arguments, not a line of text")
    return list(cmd)


def run_project_command(cmd: Sequence[str], *, kind: str, cwd: Path | str, timeout: float,
                        max_output: int = DEFAULT_MAX_OUTPUT, env: Mapping[str, str] | None = None,
                        term_grace: float = 0, data_dir: Path | str | None = None, hide: Sequence[Path | str] = (),
                        ro: Sequence[Path | str] = (), rw: Sequence[Path | str] = (), cwd_rw: bool = True,
                        network: str = "none", repo: Path | str | None = None) -> RunResult:
    """Run one project command in the sandbox. `cmd` is an argv list, never a shell line; `kind` is one of KINDS.
    `env` holds the site's own variables on top of the default-deny env. `ro` and `rw` name extra trees to bind
    (a toolchain, a cache dir, an output dir); `cwd_rw=False` binds the working dir read-only. `network` is "none"
    (a private network namespace) or "user": for setup, this computer's network behind the rule of setup_guard; for deps,
    refused (see NO_NETWORK). `repo` is the project's main checkout,
    which a worktree `cwd` must be registered in (see build_bwrap). Blocking: call it from a
    thread. The result carries the exit code (None when moshpit killed it or refused to start it), both streams, and
    which limit was hit: "timeout", "output", or "unavailable" (no sandbox here: nothing ran)."""
    inner = _argv(cmd)
    if kind not in KINDS:
        raise ValueError(f"unknown project command kind: {kind}")
    if network not in ("none", "user"):
        raise ValueError(f"unknown network mode: {network}")
    if network == "user" and kind not in NETWORK_KINDS:
        raise ValueError(f"a {kind} command never gets a network: only {', '.join(NETWORK_KINDS)} do")
    if network == "user" and kind != "setup":  # refused before anything is probed or spawned
        return RunResult(None, limit="unavailable", reason=NO_NETWORK)
    ok, why = available()
    if not ok:
        return RunResult(None, limit="unavailable", reason=why)
    if network == "user":
        if refused := setup_guard.refusal():
            return RunResult(None, limit="unavailable", reason=refused)
        inner, base = _guarded(inner)
        ro = [*ro, base]
    host_env = {"PATH": os.environ.get("PATH", DEFAULT_PATH)}
    fds: list[int] = []  # the bind fds: bwrap gets them, and moshpit closes its own once the run is over
    try:
        try:
            plain = build_bwrap(inner, cwd=Path(cwd), kind=kind, env=env,
                                data_dir=Path(data_dir) if data_dir else None, hide=hide, ro=ro, rw=rw,
                                cwd_rw=cwd_rw, fds=fds, repo=repo, own_network=network == "none")
        except SecretsUnknown as e:
            return RunResult(None, limit="unavailable", reason=e.message)
        except BindRefused as e:  # nothing ran: the caller reports it like any other refusal to start
            log.warning("a bind source was refused: %s", e)
            return RunResult(None, limit="unavailable", reason=BIND_REFUSED)
        return _run_group(plain, cwd=cwd, env=host_env, timeout=timeout,
                          max_output=max_output, term_grace=term_grace, pass_fds=fds)
    finally:
        for fd in fds:
            os.close(fd)


def _own_network(argv: Sequence[str]) -> list[str]:
    """`argv` in a network and a process space of its own, with the files as they are: nothing is hidden and nothing an
    agent names is bound. For moshpit's own launcher of two sandboxes, so that they are made as any other. Its process
    space ends with it, and it ends with moshpit: nothing it started is left."""
    return [os.path.abspath(shutil.which("bwrap") or "bwrap"), "--unshare-net", "--unshare-pid", "--die-with-parent",
            "--dev-bind", "/", "/", "--proc", "/proc", "--", *argv]


class BesideError(Exception):
    """The two sandboxes did not start, or their pipe broke. `reason` is moshpit's own text."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _two_boxes(app: list[str], check: list[str], *, kind: str, app_cwd: Path, check_cwd: Path,
               app_ro: Sequence[Path | str], app_hide: Sequence[Path | str], check_ro: Sequence[Path | str],
               check_hide: Sequence[Path | str], repo: Path | str | None, check_repo: Path | str | None,
               app_fds: list[int], check_fds: list[int], app_keep_ro: Sequence[str] = ()) -> dict:
    """The bwrap command lines of two sandboxes in the network of whoever starts them. Each has its own read-only
    trees and hidden paths. The second gets its working folder read-only."""
    try:
        return {"app": build_bwrap(app, cwd=app_cwd, kind=kind, ro=app_ro, hide=app_hide, fds=app_fds, repo=repo,
                                   own_network=False, keep_ro=app_keep_ro),
                "check": build_bwrap(check, cwd=check_cwd, kind=kind, ro=check_ro, hide=check_hide, cwd_rw=False,
                                     fds=check_fds, repo=check_repo, own_network=False),
                "app_fds": app_fds, "check_fds": check_fds}
    except SecretsUnknown as e:
        raise BesideError(e.message) from None
    except BindRefused as e:
        log.warning("a bind source was refused: %s", e)
        raise BesideError(BIND_REFUSED) from None


def run_beside(app: Sequence[str], check: Sequence[str], launcher: Callable[[dict], Sequence[str]], *, kind: str,
               cwd: Path | str, timeout: float, app_ro: Sequence[Path | str] = (), app_hide: Sequence[Path | str] = (),
               check_ro: Sequence[Path | str] = (), check_hide: Sequence[Path | str] = (),
               repo: Path | str | None = None, input_data: bytes | None = None) -> RunResult:
    """A project command and moshpit's check of it, in two sandboxes beside each other: each has its own processes,
    files and temp folders, and they share only a private loopback. `check` gets the worktree read-only.

    `launcher` is moshpit's own code and runs outside both: it gets the two bwrap command lines and their bind fds
    ({app, app_fds, check, check_fds}), and returns the argv that starts them. Its network is private already."""
    app, check = _argv(app), _argv(check)
    if kind not in KINDS:
        raise ValueError(f"unknown project command kind: {kind}")
    ok, why = available()
    if not ok:
        return RunResult(None, limit="unavailable", reason=why)
    app_fds: list[int] = []
    check_fds: list[int] = []
    try:
        try:
            job = _two_boxes(app, check, kind=kind, app_cwd=Path(cwd), check_cwd=Path(cwd), app_ro=app_ro,
                             app_hide=app_hide, check_ro=check_ro, check_hide=check_hide, repo=repo, check_repo=repo,
                             app_fds=app_fds, check_fds=check_fds)
            here = neutral.folder()
        except (BesideError, neutral.Refused) as e:
            return RunResult(None, limit="unavailable", reason=e.reason)
        return _run_group(_own_network(launcher(job)), cwd=here, env={"PATH": os.environ.get("PATH", DEFAULT_PATH)}, timeout=timeout,
                          max_output=DEFAULT_MAX_OUTPUT, pass_fds=[*app_fds, *check_fds], input_data=input_data)
    finally:
        for fd in (*app_fds, *check_fds):
            os.close(fd)


# The long-lived pair ----------------------------------------------------------------------------------------------

PAIR_LOG_BYTES = 16_384  # of what the two boxes print beside the replies: all that is ever held of it
BROWSER_FOLDERS = (".cache/ms-playwright",)  # below HOME, in toolchain_ro: not for the app's box
# moshpit's launcher of a long-lived pair. It starts two sandboxes and nothing else, and it touches no byte of them: the
# second holds the pipes to moshpit itself. When it ends, its process space ends. The two boxes share one log pipe,
# which the app can also read: the browser box must print nothing private there, and its log lines can go missing.
_PAIR = """
import json, subprocess, sys
job = json.loads(sys.argv[1])
app = subprocess.Popen(job["app"], pass_fds=job["app_fds"], stdin=subprocess.DEVNULL, stdout=2)
sys.exit(subprocess.run(job["check"], pass_fds=job["check_fds"]).returncode)
"""


def _started_at(pid: int) -> str | None:
    """The start time of a process that has not ended yet, else None. With the pid it names one process."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:  # /proc: a bounded kernel file, not a project file
            state, *rest = f.read(4096).decode(errors="replace").rpartition(")")[2].split()
    except OSError:
        return None
    return None if state in ("Z", "X") else rest[18]


def _first_process(info: int) -> int | None:
    """The pid from what bwrap wrote to --info-fd; None when it ended without saying."""
    said = b""
    while b"}" not in said and len(said) < 4096 and (chunk := os.read(info, 4096)):
        said += chunk
    try:
        return int(json.loads(said)["child-pid"])
    except (ValueError, KeyError, TypeError):
        return None


class Pair:
    """Two sandboxes that stay: moshpit writes lines to the second one and reads lines from it. Made by start_beside."""

    def __init__(self, argv: list[str], *, cwd: str, pass_fds: Sequence[int], folder: str) -> None:
        self.ended = False
        self._folder = folder
        self._said = bytearray()
        self._io = threading.RLock()  # held while a pipe is used, and to close them
        self._tail = bytearray()
        info, info_w = os.pipe()
        started = threading.Event()
        failed: list[BaseException] = []

        def own() -> None:
            # The thread that starts it lives as long as it does: --die-with-parent counts from that thread.
            try:
                self._proc = subprocess.Popen(
                    [argv[0], "--info-fd", str(info_w), *argv[1:]], cwd=cwd, start_new_session=True,
                    env={"PATH": os.environ.get("PATH", DEFAULT_PATH)}, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, pass_fds=(*pass_fds, info_w))
            except OSError as e:
                failed.append(e)
                return
            finally:
                started.set()
            self._proc.wait()

        try:
            try:
                threading.Thread(target=own, daemon=True).start()
                started.wait()
            finally:
                os.close(info_w)
            if failed:
                raise BesideError("the sandboxes did not start") from failed[0]
            # The first process of its process space: once that one has ended, the kernel has ended all of them.
            self._first = _first_process(info)
        finally:
            os.close(info)
        self._since = None if self._first is None else _started_at(self._first)
        self._logger = threading.Thread(target=self._keep_log, daemon=True)
        self._logger.start()
        os.set_blocking(self._proc.stdin.fileno(), False)  # type: ignore[union-attr]
        os.set_blocking(self._proc.stdout.fileno(), False)  # type: ignore[union-attr]  # the box can read it back
        if self._first is None:
            self.close()
            raise BesideError("the sandboxes did not start")

    def _keep_log(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            while chunk := self._proc.stderr.read1(65536):  # type: ignore[union-attr]
                self._tail += chunk
                del self._tail[:-PAIR_LOG_BYTES]

    @property
    def log(self) -> bytes:
        """The end of what the two boxes printed beside the replies. The project's code writes it, and can read it."""
        return bytes(self._tail)

    def _broken(self, why: str) -> BesideError:
        self.close()
        return BesideError(why)

    def _ready(self, fd: int, event: int, deadline: float) -> bool:
        poll = select.poll()  # not select.select: a server has descriptors over its limit
        poll.register(fd, event)
        return bool(poll.poll(max(0.0, deadline - time.monotonic()) * 1000))

    def send(self, data: bytes, *, timeout: float) -> None:
        """Write `data` to the second box. BesideError, with the pair closed, when it does not take it in time."""
        with self._io:
            self._send(data, timeout)

    def _send(self, data: bytes, timeout: float) -> None:
        if self.ended:
            raise BesideError("the sandboxes have ended")
        deadline, left = time.monotonic() + timeout, memoryview(data)
        fd = self._proc.stdin.fileno()  # type: ignore[union-attr]
        while left:
            if not self._ready(fd, select.POLLOUT, deadline):
                raise self._broken("the request was not read in time")
            try:
                left = left[os.write(fd, left):]
            except BlockingIOError:
                continue
            except OSError:
                raise self._broken("the sandboxes have ended") from None

    def read_line(self, max_bytes: int, *, timeout: float) -> bytes:
        """The next line of the second box, without its end. BesideError, with the pair closed, when none comes in time,
        when it is longer than `max_bytes`, or when the box has ended: a late line is never taken for a later one."""
        with self._io:
            return self._read_line(max_bytes, timeout)

    def _read_line(self, max_bytes: int, timeout: float) -> bytes:
        if self.ended:
            raise BesideError("the sandboxes have ended")
        deadline = time.monotonic() + timeout
        fd = self._proc.stdout.fileno()  # type: ignore[union-attr]
        while (end := self._said.find(b"\n")) < 0 and len(self._said) <= max_bytes:
            if not self._ready(fd, select.POLLIN, deadline):
                raise self._broken("no reply in time")
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                continue
            if not chunk:
                raise self._broken("the sandboxes have ended")
            self._said += chunk
        if end < 0 or end > max_bytes:
            raise self._broken("the reply is too long")
        line = bytes(self._said[:end])
        del self._said[:end + 1]
        return line

    def close(self, *, wait: float = 10) -> bool:
        """Kill everything in both boxes. True once it is seen to have ended; False when it has not, and then close
        can be called again. `wait` bounds each of its two waits, not the call: the call can take about twice `wait`
        and 2 more seconds."""
        if self.ended:
            return True
        deadline = time.monotonic() + wait
        if self._first is not None and self._since is not None:
            while _started_at(self._first) == self._since:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(self._first, signal.SIGKILL)
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.01)
        if self._proc.poll() is None:  # once reaped, its number may belong to another process
            _kill_group(self._proc.pid)
        try:
            self._proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            return False
        self._logger.join(2)
        with self._io:  # a send or a read of another thread ends first: the boxes are dead, so it does
            for pipe in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
                with contextlib.suppress(OSError):
                    pipe.close()  # type: ignore[union-attr]
            self.ended = True  # with the pipes: whoever takes the lock next must not use them
        with contextlib.suppress(OSError):
            os.rmdir(self._folder)  # empty: the box had it read-only
        return True


def start_beside(app: Sequence[str], browser: Sequence[str], *, cwd: Path | str, kind: str,
                 app_ro: Sequence[Path | str] = (), app_hide: Sequence[Path | str] = (),
                 browser_ro: Sequence[Path | str] = (), browser_hide: Sequence[Path | str] = (),
                 repo: Path | str | None = None) -> Pair:
    """Start a project command and moshpit's browser in two sandboxes that stay until Pair.close, moshpit's end, or the
    end of the second one. They share only a private loopback. The app runs in `cwd` and never gets the browser folders
    of the toolchain, and cannot write in `cwd/.claude`. The browser runs in an empty folder of its own, and `cwd` and
    `repo` are hidden from it. A tree of `app_ro` or `browser_ro` that is inside or holds a hidden path of its box is
    refused. BesideError when they do not start."""
    app, browser = _argv(app), _argv(browser)
    if kind not in KINDS:
        raise ValueError(f"unknown project command kind: {kind}")
    ok, why = available()
    if not ok:
        raise BesideError(why)
    app_fds: list[int] = []
    browser_fds: list[int] = []
    folder = os.path.realpath(tempfile.mkdtemp(prefix="moshpit-browser-"))
    pair = None
    try:
        job = _two_boxes(app, browser, kind=kind, app_cwd=Path(cwd), check_cwd=Path(folder), app_ro=app_ro,
                         app_hide=[*app_hide, *(Path.home() / f for f in BROWSER_FOLDERS)], check_ro=browser_ro,
                         check_hide=[*browser_hide, cwd, *([repo] if repo else [])], repo=repo, check_repo=None,
                         app_fds=app_fds, check_fds=browser_fds,
                         app_keep_ro=(".claude",))
        try:
            here = neutral.folder()
        except neutral.Refused as e:
            raise BesideError(e.reason) from None
        launcher = [sys.executable, "-I", "-c", _PAIR, json.dumps(job)]
        pair = Pair(_own_network(launcher), cwd=str(here), pass_fds=[*app_fds, *browser_fds], folder=folder)
        return pair
    finally:
        for fd in (*app_fds, *browser_fds):
            os.close(fd)
        if pair is None:
            with contextlib.suppress(OSError):
                os.rmdir(folder)


def spawn_group(cmd: Sequence[str], *, cwd, stdout, env: Mapping[str, str] | None = None,
                pass_fds: Sequence[int] = ()) -> subprocess.Popen:
    """Start a long-running command in its own process group, for moshpit's own drivers: the mobile check driver
    starts the app's sandbox, the render driver starts Chrome. An argv list, no shell."""
    return subprocess.Popen(_argv(cmd), cwd=cwd,
                            env=None if env is None else dict(env),
                            stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.STDOUT, start_new_session=True,
                            pass_fds=tuple(pass_fds))
