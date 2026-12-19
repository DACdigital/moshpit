"""The one runner for project commands: test, merge check, setup, acceptance, mobile check, deps and render.

Agents write the code these commands run, so nothing else in moshpit starts it. Every call site gives the runner its
command from moshpit's stored project config (or committed main), never from the worktree's project.yaml.
A guard test (tests/test_project_command_guard.py) fails when another module runs `shell=True` or a project command.
"""

import errno
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from moshpit.safe_read import read_text_safe

log = logging.getLogger(__name__)
BIND_REFUSED = "a bind source was refused (see the server log)"  # the detail can hold a path: it stays in the log
NO_BIND_FD = ("this bubblewrap cannot bind an open fd (--bind-fd, bubblewrap 0.8.0 or later): no project command "
              "runs without it")

DEFAULT_MAX_OUTPUT = 4_000_000  # bytes per stream
KINDS = ("test", "merge_check", "setup", "acceptance", "mobile", "deps", "render")
NETWORK_KINDS = ("setup", "deps")  # package registries: the only commands that get any network
NET_DNS = "10.0.2.3"
# Host loopback and the gateway-to-host mapping are off; no port is forwarded into or out of the sandbox.
# `-4`: IPv4 only. The user network has no IPv6 at all, so the host's IPv6 addresses and ::1 are not reachable.
PASTA_OPTS = ("-4", "--config-net", "--no-map-gw", "-t", "none", "-u", "none", "-T", "none", "-U", "none",
              "--address", "10.0.2.15", "--netmask", "255.255.255.0", "--gateway", "10.0.2.2",
              "--dns-forward", NET_DNS)
NO_USER_NET = ("pasta is not installed: setup and package installs do not run without a user-mode network, "
               "because they must never get the host network (install passt: apt install passt)")


def user_net_tool() -> tuple[str, str] | None:
    """(name, path) of the user-mode network tool: pasta (the only one); None when it is not installed."""
    exe = shutil.which("pasta")
    return ("pasta", exe) if exe else None


@dataclass
class RunResult:
    returncode: int | None
    stdout: str = ""
    stderr: str = ""
    limit: str | None = None  # "timeout" or "output" when moshpit killed the command, else None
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


def _term_descendants(root: int, spare_children: bool = False) -> None:
    """SIGTERM every process below `root` that is not bubblewrap itself (best effort, Linux /proc).
    `spare_children`: not the direct children of `root` either (pasta under the watcher)."""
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
        if comm.get(pid) != "bwrap" and not (spare_children and parent.get(pid) == root):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass


# The watcher: the parent of pasta, and a child subreaper, so every process of the run that loses its parent (bwrap
# when pasta dies first, anything that double-forks) is reparented to it and never to init. It starts pasta itself, so
# there is no moment when pasta runs and nothing watches it. It ends the run's whole tree, walking /proc again until
# nothing is left below it, in two cases: the lifeline pipe gives EOF (moshpit's end closed: moshpit died, however it
# died, or it ends the run at a limit), or pasta exits (what pasta left behind goes too). Pasta gets no parent-death
# signal: it would kill pasta first, and the tree must still hang together when the watcher walks it. The watcher
# exits with pasta's exit status.
_WATCHER = """\
import ctypes, os, select, signal, subprocess, sys, time
if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
    sys.stderr.write('moshpit: the sandbox watcher cannot become a subreaper\\n')
    sys.exit(126)
life, me, status, child = int(sys.argv[1]), os.getpid(), None, None
keep = tuple(int(x) for x in sys.argv[2].split(',') if x)  # the bind fds: pasta and bwrap get them

def below():
    parent, dead = {}, set()
    for d in os.listdir('/proc'):
        if d.isdigit():
            try:
                with open('/proc/%s/stat' % d, 'rb') as f:
                    t = f.read(4096).decode(errors='replace').rpartition(')')[2].split()
                parent[int(d)] = int(t[1])
                if t[0] in ('Z', 'X'):
                    dead.add(int(d))
            except (OSError, IndexError, ValueError):
                pass
    out, frontier = set(), {me}
    while frontier:
        frontier = {p for p, pp in parent.items() if pp in frontier and p not in out}
        out |= frontier
    return out - dead

def reap():
    global status
    while True:
        try:
            pid, st = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
            return
        if child is not None and pid == child.pid:
            status = st

def kill_all():
    end = time.monotonic() + 60
    while time.monotonic() < end:
        reap()
        left = below()
        if not left:
            return
        for p in left:
            try:
                os.kill(p, signal.SIGKILL)
            except OSError:
                pass
        time.sleep(0.002)

try:
    child = subprocess.Popen(sys.argv[3:], stdin=subprocess.DEVNULL, pass_fds=keep)
    for fd in keep:
        os.close(fd)
except OSError as e:
    sys.stderr.write('moshpit: cannot start %s: %s\\n' % (sys.argv[3], e))
    sys.exit(127)
while status is None:
    if select.select([life], [], [], 0.05)[0] and not os.read(life, 64):
        kill_all()
        sys.exit(137)
    reap()
kill_all()
if os.WIFSIGNALED(status):
    try:
        signal.signal(os.WTERMSIG(status), signal.SIG_DFL)
    except (OSError, ValueError):
        pass
    os.kill(me, os.WTERMSIG(status))
sys.exit(os.waitstatus_to_exitcode(status))
"""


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

    def text(self) -> str:
        return b"".join(self.buf).decode(errors="replace")


def _run_group(argv: Sequence[str], *, cwd, env: Mapping[str, str] | None, timeout: float, max_output: int,
               term_grace: float = 0, input_devnull: bool = True, die_with_parent: bool = False,
               pass_fds: Sequence[int] = ()) -> RunResult:
    """Run `argv` in its own session and process group. At the timeout or output cap the whole group is killed.
    `die_with_parent`: `argv` runs under the watcher (see _WATCHER), which ends its whole tree when moshpit dies or
    the run ends. moshpit holds the write end of the watcher's lifeline pipe and never writes to it. `pass_fds`: the
    bind fds of build_bwrap, inherited by `argv` (through the watcher and pasta); the caller closes its own."""
    life_r = life_w = None
    if die_with_parent:
        life_r, life_w = os.pipe()  # both ends close-on-exec: no other child of moshpit inherits the write end
        argv = [sys.executable, "-I", "-c", _WATCHER, str(life_r), ",".join(str(fd) for fd in pass_fds), *argv]
    try:
        proc = subprocess.Popen(list(argv), cwd=cwd, env=None if env is None else dict(env),
                                stdin=subprocess.DEVNULL if input_devnull else None, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, start_new_session=True,
                                pass_fds=tuple(pass_fds) + (() if life_r is None else (life_r,)))
    except BaseException:
        if life_w is not None:
            os.close(life_w)
        raise
    finally:
        if life_r is not None:
            os.close(life_r)
    over = threading.Event()
    readers = [_Capture(proc.stdout, max_output, over), _Capture(proc.stderr, max_output, over)]
    for r in readers:
        r.start()
    limit = None
    waiter = threading.Thread(target=proc.wait, daemon=True)
    waiter.start()
    end = timeout
    step = 0.05
    waited = 0.0
    while waiter.is_alive():
        waiter.join(step)
        waited += step
        if over.is_set():
            limit = "output"
            break
        if waited >= end:
            limit = "timeout"
            break
    if term_grace:  # SIGTERM first, so a process that can exit cleanly does
        # Not to bwrap itself (it would die, and take the sandbox with it at once): to what runs below it.
        # Under the watcher, not to pasta either: it is the network of what runs below it.
        _term_descendants(proc.pid, spare_children=life_w is not None)
        try:
            proc.wait(timeout=term_grace)
        except subprocess.TimeoutExpired:
            pass
    if life_w is not None:  # the watcher ends the whole tree, as it would if moshpit died
        os.close(life_w)
        try:
            proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            pass
    _kill_group(proc.pid)  # at a limit, or to stop helpers the leader left behind (they would hold the pipes)
    proc.wait()
    for r in readers:
        r.join(2)  # a child that escaped the group may hold the pipe open: do not wait for it
    reason = {"timeout": f"timed out after {int(timeout)}s",
              "output": f"output over {max_output} bytes", None: ""}[limit]
    return RunResult(None if limit else proc.returncode, readers[0].text(), readers[1].text(), limit, reason)


# bubblewrap -----------------------------------------------------------------------------------------------------

# Same allow list as the forge work's privacy.BASE_ENV / privacy.PROJECT_ENV, and the same refusal of credential-looking
# names: a name on neither list is never passed, whatever the process env holds.
BASE_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TERM")
PROJECT_ENV = ("VIRTUAL_ENV", "UV_CACHE_DIR", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME")
_SECRET_NAME = re.compile(r"^(SSH_AUTH_SOCK$|GIT_|GH_|GITHUB_|GITLAB_|AWS_|GOOGLE_|AZURE_|MOSHPIT_FORGE_)|(_TOKEN|_KEY)$",
                          re.ASCII)
HIDDEN_IN_HOME = (".ssh", ".config/gh", ".config/glab-cli")
SYSTEM_RO = ("/usr", "/opt")  # and /etc, entry by entry
SYSTEM_LINKS = ("/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32")
DEFAULT_PATH = "/usr/local/bin:/usr/bin:/bin"

_protected: list[Path] = []  # moshpit data dirs: set once at start by the app (and by tests)


def protect(data_dir: Path | str) -> None:
    """Register a moshpit data dir that no project command may see."""
    p = Path(data_dir).resolve()
    if p not in _protected:
        _protected.append(p)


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


def available() -> tuple[bool, str]:
    """(True, "") when bubblewrap can start a sandbox here, else (False, why). The probe result is kept."""
    exe = shutil.which("bwrap")
    if not exe:
        return False, "bubblewrap (bwrap) is not installed: no project command runs without it"
    if exe not in _probe:
        r = subprocess.run([exe, "--ro-bind", "/", "/", "--unshare-pid", "--unshare-net", "--die-with-parent", "true"],
                           capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=20)
        _probe[exe] = None if r.returncode == 0 else (
            "bubblewrap cannot start a sandbox here (are unprivileged user namespaces off?): "
            f"{(r.stderr or '').strip()[:200]}")
        if _probe[exe] is None:  # every source but the system dirs is bound by fd: a bwrap without it runs nothing
            fd = os.open("/usr", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                r = subprocess.run([exe, "--ro-bind", "/", "/", "--ro-bind-fd", str(fd), "/usr", "--unshare-pid",
                                    "--unshare-net", "--die-with-parent", "true"], capture_output=True, text=True,
                                   stdin=subprocess.DEVNULL, timeout=20, pass_fds=(fd,))
            finally:
                os.close(fd)
            _probe[exe] = None if r.returncode == 0 else NO_BIND_FD
    why = _probe[exe]
    return (True, "") if why is None else (False, why)


def _inside(p: Path, roots: Sequence[Path]) -> bool:
    return any(p == r or p.is_relative_to(r) for r in roots)


class BindRefused(ValueError):
    """A bind source the sandbox must not bind: a symlink, HOME, the root, or a tree that is or holds a secret."""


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


def _git_dirs(cwd: str, dot_git_fd: int) -> tuple[str, str] | None:
    """(git dir, common dir) named by the worktree's `.git` file, open on `dot_git_fd`; None when it names none. The
    git dir is the common dir itself, or `<common>/worktrees/<id>` (a linked worktree); its `commondir` file, if any,
    must lead to that same common dir, and the common dir must be a git dir (HEAD and objects). The whole common dir
    (objects, refs, config, and the worktree's own git dir inside it) is bound read-only, and so is the `.git` file:
    nothing of git is writable, so a test command cannot change what moshpit's later host-side git calls use. The main
    checkout's working files stay hidden."""
    try:
        line = _read_small(dot_git_fd).strip()
    except (OSError, BindRefused):
        raise BindRefused(f"{cwd}/.git: unreadable") from None
    if not line.startswith("gitdir:"):
        return None
    gitdir = os.path.normpath(os.path.join(cwd, line.split(":", 1)[1].strip()))
    common = os.path.dirname(os.path.dirname(gitdir)) if os.path.basename(os.path.dirname(gitdir)) == "worktrees" \
        else gitdir
    cd = os.path.join(gitdir, "commondir")
    fd = _open_nofollow(cd)
    if fd is not None:
        try:
            named = os.path.normpath(os.path.join(gitdir, _read_small(fd).strip()))
        finally:
            os.close(fd)
        if named != common:
            raise BindRefused(f"{gitdir}: its commondir is not the dir that holds it")
    for part in ("HEAD", "objects"):
        fd = _open_nofollow(os.path.join(common, part))
        if fd is None:
            raise BindRefused(f"{common}: not a git dir")
        os.close(fd)
    return gitdir, common


def secret_paths(data_dir: Path | None, extra: Sequence[Path | str] = ()) -> list[Path]:
    """Everything no project command may see: the data dirs (database, mcp.token, session.token, forge tokens,
    read-programs.json), every project's push key named in integrations.yaml, and the operator's ssh, gh and glab
    config."""
    home = Path.home()
    out = [home / h for h in HIDDEN_IN_HOME]
    dirs = [Path(d).resolve() for d in ([data_dir] if data_dir else [])] + list(_protected)
    for d in dirs:
        out.append(d)
        out.extend(_push_keys(d))
    out.extend(Path(p) for p in extra)
    seen, res = set(), []
    for p in out:
        try:
            rp = p.expanduser().resolve()
        except OSError:
            continue
        for q in {p.expanduser(), rp}:
            if q not in seen:
                seen.add(q)
                res.append(q)
    return res


def _push_keys(data_dir: Path) -> list[Path]:
    """The `push.key` paths of integrations.yaml (best effort: an unreadable file hides nothing more)."""
    import yaml
    try:
        data = yaml.safe_load(read_text_safe(data_dir / "integrations.yaml", max_bytes=1_000_000))
    except (OSError, ValueError, yaml.YAMLError):
        return []
    keys = []
    for proj in (data.values() if isinstance(data, dict) else ()):
        push = proj.get("push") if isinstance(proj, dict) else None
        if isinstance(push, dict) and push.get("key"):
            keys.append(Path(str(push["key"])).expanduser())
    return keys


def build_bwrap(inner: Sequence[str], *, cwd: Path, kind: str, env: Mapping[str, str] | None = None,
                data_dir: Path | None = None, hide: Sequence[Path | str] = (), ro: Sequence[Path | str] = (),
                rw: Sequence[Path | str] = (), cwd_rw: bool = True, unshare_net: bool = True,
                resolver: str | None = None, fds: list[int]) -> list[str]:
    """The bwrap command line. Read-only system dirs, the worktree read-write, a private /tmp, HOME and /proc, and
    nothing else: the hidden paths are masked even when they sit inside a bound tree.

    Only the fixed system dirs are bound by path. Every other source (BIND_SOURCES) is opened here with no symlink
    in its path, checked on that open fd, and bound by the fd (--bind-fd, --ro-bind-fd): an agent that swaps a source
    for a symlink after the check still gets the dir that was checked. The fds are appended to `fds`: the caller
    passes them to bwrap and closes them after the spawn (on an error here they are closed already). `resolver`: the
    nameserver of the sandbox's own /etc/resolv.conf, given to bwrap as data (--ro-bind-data)."""
    start = len(fds)
    try:
        return _build_bwrap(inner, cwd=cwd, kind=kind, env=env, data_dir=data_dir, hide=hide, ro=ro, rw=rw,
                            cwd_rw=cwd_rw, unshare_net=unshare_net, resolver=resolver, fds=fds)
    except BaseException:
        for fd in fds[start:]:
            os.close(fd)
        del fds[start:]
        raise


# Every source build_bwrap binds by an open fd. Each `bind_fd` call there names one, and tests/test_bind_sources.py has
# a row per source: a new bind source without a row fails that test.
BIND_SOURCES = ("cwd", ".git", "git common dir", "ro", "rw", "PATH dir", "toolchain")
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
                 rw: Sequence[Path | str], cwd_rw: bool, unshare_net: bool, resolver: str | None,
                 fds: list[int]) -> list[str]:
    exe = shutil.which("bwrap") or "bwrap"
    home = Path.home()
    secrets = secret_paths(data_dir, hide)
    hidden_home = [home / h for h in HIDDEN_IN_HOME]
    never = _ids([Path("/"), home, *secrets])  # the same dirs by identity: a bind mount or a moved dir is no way round
    a = [exe, "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-cgroup-try", "--die-with-parent",
         "--new-session", "--cap-drop", "ALL", "--clearenv"]
    if unshare_net:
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
        if not writable and _inside(p, ro_roots) and opened is None:
            return True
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
    # /etc entry by entry, so that resolv.conf (a symlink into /run on many hosts) can be replaced by the sandbox's own
    # in a networked run, and is absent in the others: no network, no resolver.
    a.extend(["--tmpfs", "/etc"])
    for name in sorted(os.listdir("/etc")):
        ep = Path("/etc") / name
        if name == "resolv.conf" or _inside(ep, secrets):
            continue
        if ep.is_symlink():
            a.extend(["--symlink", os.readlink(ep), str(ep)])
        else:
            _bind_system(a, str(ep), str(ep))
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
        git = _git_dirs(cwd_s, dot_git_fd)
    # The main checkout: its files are not bound, so a PATH dir inside it (outside this worktree) is not either.
    checkouts = [Path(git[1]).parent] if git and Path(git[1]).name == ".git" else []
    visible_path = []
    for d in os.environ.get("PATH", DEFAULT_PATH).split(":"):
        if not d.startswith("/"):
            continue  # empty and relative entries mean "the directory moshpit happens to be in": never bound
        p = Path(d)
        if not p.is_dir():
            continue
        rp = p.resolve()  # the operator's PATH: a symlink is judged by where it leads, and that is bound (by fd)
        if _inside(rp, [home / ".claude", home / ".config"]):  # agent and tool config: never a tool dir for a command
            continue
        if rp in (home, Path("/")) or _inside(rp, secrets) or any(s.is_relative_to(rp) for s in secrets if rp != s):
            continue
        if any(_inside(rp, [c]) for c in checkouts) and not _inside(rp, [cwd]):
            continue
        if not _inside(rp, roots) and not _inside(rp, [cwd]):
            if not bind_fd(str(rp), source="PATH dir", writable=False, refuse=False, holds_secret=True,
                           inside_secret=True):
                continue
        visible_path.append(d)
    for tree in toolchain_ro():  # moshpit's own list; uv may link its pythons: judged by where they lead
        bind_fd(str(Path(tree).resolve()), source="toolchain", writable=False, refuse=False, holds_secret=True,
                inside_secret=True)
    for ro_tree in ro:  # a read-only tree that is HOME, a secret, holds one or is inside a HOME secret is skipped; a
        # symlink in its path is refused. A tree the operator keeps under the data dir (a repo there) is bound.
        bind_fd(agent_path(ro_tree), source="ro", writable=False, refuse=False, holds_secret=True)
    if git:  # from the `.git` file, which an agent wrote: HOME, the root, a secret or the data dir itself, and a tree
        # inside a HOME secret, are refused. A repo the operator keeps under the data dir is bound, as its worktree is.
        bind_fd(git[1], source="git common dir", writable=False, refuse=True)
    bind_fd(cwd_s, source="cwd", writable=cwd_rw, refuse=True)
    for rw_tree in rw:
        bind_fd(agent_path(rw_tree), source="rw", writable=True, refuse=True, inside_secret=True)
    # The worktree's `.git` (a file, or a whole dir in a plain clone) is read-only over the worktree: it names the git
    # dir and config of every later git call on this worktree. Bound from the fd it was read from.
    if dot_git_fd is not None:
        bind_fd(dot_git, source=".git", writable=False, refuse=True, opened=dot_git_fd)
    for s in secrets:  # a hidden path inside a bound tree is covered; one outside is not mounted at all
        if s.exists() and _inside(s, roots) and not cwd.is_relative_to(s):
            if s.is_dir():
                a.extend(["--tmpfs", str(s)])
            else:
                _bind_system(a, "/dev/null", str(s))
    if resolver is not None:
        # A pipe, not a file on disk: bwrap reads it to EOF. The text is far below the pipe buffer, so this never blocks.
        rfd, wfd = os.pipe()
        fds.append(rfd)
        try:
            os.write(wfd, f"nameserver {resolver}\n".encode())
        finally:
            os.close(wfd)
        a.extend(["--ro-bind-data", str(rfd), "/etc/resolv.conf"])
    a.extend(["--chdir", cwd_s])
    for k, v in project_env(env, str(home), ":".join(visible_path) or DEFAULT_PATH, kind=kind).items():
        a.extend(["--setenv", k, v])
    a.append("--")
    a.extend(inner)
    return a


def toolchain_ro() -> list[Path]:
    """Read-only trees every project command may see besides the system dirs and PATH: the python builds that uv
    manages (a project's .venv/bin/python links into them) and the Playwright browsers. None holds a credential.
    A fixed list: no env var or config adds a bind, so nothing hidden can be re-exposed from outside the code.
    Other caches and tools are the call site's own `ro`."""
    home = Path.home()
    return [home / ".local/share/uv/python", home / ".cache/ms-playwright"]


def python_runtime() -> list[Path]:
    """Read-only trees a python child of moshpit needs inside the sandbox: its venv, the base python, and the dir
    that holds the moshpit package (the source tree of an editable install). moshpit's own, so resolved here: the
    runner refuses a `ro` tree with a symlink in its path."""
    import moshpit
    return [Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve(), Path(moshpit.__file__).resolve().parent.parent]


def run_project_command(cmd: str | Sequence[str], *, kind: str, cwd: Path | str, timeout: float,
                        max_output: int = DEFAULT_MAX_OUTPUT, env: Mapping[str, str] | None = None,
                        term_grace: float = 0, data_dir: Path | str | None = None, hide: Sequence[Path | str] = (),
                        ro: Sequence[Path | str] = (), rw: Sequence[Path | str] = (), cwd_rw: bool = True,
                        network: str = "none") -> RunResult:
    """Run one project command in the sandbox. `cmd` is a shell string or an argv list; `kind` is one of KINDS.
    `env` holds the site's own variables on top of the default-deny env. `ro` and `rw` name extra trees to bind
    (a toolchain, a cache dir, an output dir); `cwd_rw=False` binds the working dir read-only. `network` is "none"
    (a private network namespace) or "user" (a user-mode stack, see the network part). Blocking: call it from a
    thread. The result carries the exit code (None when moshpit killed it or refused to start it), both streams, and
    which limit was hit: "timeout", "output", or "unavailable" (no sandbox here: nothing ran)."""
    if kind not in KINDS:
        raise ValueError(f"unknown project command kind: {kind}")
    if network not in ("none", "user"):
        raise ValueError(f"unknown network mode: {network}")
    if network == "user" and kind not in NETWORK_KINDS:
        raise ValueError(f"a {kind} command never gets a network: only {', '.join(NETWORK_KINDS)} do")
    ok, why = available()
    if not ok:
        return RunResult(None, limit="unavailable", reason=why)
    tool = user_net_tool() if network == "user" else None
    if network == "user" and not tool:
        return RunResult(None, limit="unavailable", reason=NO_USER_NET)
    inner = ["/bin/sh", "-c", cmd] if isinstance(cmd, str) else list(cmd)
    host_env = {"PATH": os.environ.get("PATH", DEFAULT_PATH)}
    common: dict = dict(cwd=Path(cwd), kind=kind, env=env, data_dir=Path(data_dir) if data_dir else None, hide=hide,
                        ro=ro, rw=rw, cwd_rw=cwd_rw)
    fds: list[int] = []  # the bind fds: bwrap gets them, and moshpit closes its own once the run is over
    try:
        if not tool:
            try:
                plain = build_bwrap(inner, fds=fds, **common)
            except BindRefused as e:  # nothing ran: the caller reports it like any other refusal to start
                log.warning("a bind source was refused: %s", e)
                return RunResult(None, limit="unavailable", reason=BIND_REFUSED)
            return _run_group(plain, cwd=cwd, env=host_env, timeout=timeout,
                              max_output=max_output, term_grace=term_grace, pass_fds=fds)
        # pasta makes the user and network namespaces and runs bwrap in them: no `--unshare-net` for bwrap.
        # No --map-host-loopback, --no-map-gw: the gateway address is not mapped to the host either.
        try:
            bw = build_bwrap(inner, unshare_net=False, resolver=NET_DNS, fds=fds, **common)
        except BindRefused as e:
            log.warning("a bind source was refused: %s", e)
            return RunResult(None, limit="unavailable", reason=BIND_REFUSED)
        argv = [tool[1], *PASTA_OPTS, "--", *bw]
        # bwrap's parent is pasta here, so bwrap's own --die-with-parent only ties the sandbox to pasta. The watcher
        # (pasta's parent and subreaper) ends pasta, bwrap and all below them when moshpit dies.
        return _run_group(argv, cwd=cwd, env=host_env, timeout=timeout, max_output=max_output,
                          term_grace=term_grace, die_with_parent=True, pass_fds=fds)
    finally:
        for fd in fds:
            os.close(fd)


def spawn_group(cmd: str, *, cwd, stdout, env: Mapping[str, str] | None = None) -> subprocess.Popen:
    """Start a long-running shell command in its own process group (for code that is already inside the sandbox:
    the mobile check driver starts the app with it)."""
    return subprocess.Popen(cmd, shell=True, cwd=cwd, env=None if env is None else dict(env),
                            stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.STDOUT, start_new_session=True)
