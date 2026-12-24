"""The temp folder of one test run: in memory when there is room, else on disk, and always deleted.

`python3 tools/tmpfolder.py CMD ARGS` makes a folder, replaces `@TMP@` in the arguments with it, runs CMD, stops
every process CMD left behind and deletes the folder, also after TERM, HUP or INT. Python tools use `folder()`.

A folder goes into /dev/shm when MemAvailable covers a reserve plus RUN_CAP for each live run in memory, this one
included, and /dev/shm itself has RUN_CAP free. Else it goes into /tmp (or PREPUSH_TMP_BASE). In CI it goes into
/tmp unless the job sets TEST_TMP_CI_MEMORY.

Every run first deletes the leftovers of killed runs. It deletes a folder only when the folder has our name, is a real
folder of this user and carries our mark (process id, start time, boot, pid namespace) of a run that is gone. A folder
with our name and no mark is removed only when it is empty and older than a day. No link is ever followed.

TEST_TMP_SHM_ROOT, TEST_TMP_DISK_ROOT, TEST_TMP_MEMINFO and TEST_TMP_GRACE exist so that tests can fake the machine.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import fcntl
import os
import re
import signal
import stat
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping
from pathlib import Path

PREFIX = "mpt-"  # short: tests make unix sockets below the folder, and their paths have a length limit
NAME = re.compile(r"mpt-[a-z0-9_]{8}")
MARK = ".run"
MAGIC = "moshpit-test-tmp"
GIB = 1024**3
RUN_CAP = 6 * GIB  # the memory cap of one run (scripts/test.sh)
RESERVE = 4 * GIB  # left for everything else on the machine
UNMARKED_AGE = 24 * 3600
PR_SET_CHILD_SUBREAPER = 36


def _start_time(pid: int) -> str | None:
    """Field 22 of /proc/PID/stat, or None when the process is gone (a zombie is gone)."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()
    except (OSError, IndexError):
        return None
    return None if fields[0] in (b"Z", b"X") else fields[19].decode()


def _boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return "unknown"


def _namespace() -> str:
    """The pid namespace: a process id means something only inside it."""
    try:
        return os.readlink("/proc/self/ns/pid")
    except OSError:
        return "unknown"


def _read_mark(path: Path) -> tuple[str, int, str, str] | None:
    """(boot id, pid, start time, pid namespace) of our mark in `path`, or None. A link or a special file is not read."""
    try:
        fd = os.open(path / MARK, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return None
        magic, boot, owner = os.read(fd, 512).decode().split("\n")[:3]
        pid, start, namespace = owner.split()
        return (boot, int(pid), start, namespace) if magic == MAGIC else None
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)


def _used_by_a_process(path: Path) -> bool:
    """Does a process of this user work in `path` or name it in its command line? Such a process may outlive the owner."""
    wanted = os.fsencode(path)
    for proc in Path("/proc").glob("[0-9]*"):
        if proc.name == str(os.getpid()):
            continue
        try:
            if proc.stat().st_uid != os.getuid():
                continue
            if wanted in (proc / "cmdline").read_bytes():
                return True
            if (os.fsencode(os.readlink(proc / "cwd")) + b"/").startswith(wanted + b"/"):
                return True
        except OSError:
            continue
    return False


def _running(mark: tuple[str, int, str, str]) -> bool:
    """A run we cannot see, from another pid namespace of this boot, counts as running."""
    boot, pid, start, namespace = mark
    return boot == _boot_id() and (namespace != _namespace() or _start_time(pid) == start)


def _empty_dir(fd: int, device: int) -> None:
    """Delete everything in the open folder `fd`, the mark last. Links are removed, never followed. The mark stays when
    something else could not be deleted, so that the next start tries again."""
    failed = False
    for name in sorted(os.listdir(fd), key=lambda n: n == MARK):
        if failed and name == MARK:
            return
        try:
            info = os.lstat(name, dir_fd=fd)
            if stat.S_ISDIR(info.st_mode):
                _remove_dir(fd, name, device)
            else:
                os.unlink(name, dir_fd=fd)
        except (OSError, RecursionError):
            failed = True


def _remove_dir(parent: int, name: str, device: int) -> None:
    """Delete the folder `name` in the open folder `parent`. Another file system (a mount) is left alone and raises
    OSError, so that the folder keeps its mark."""
    handle = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent)
    try:
        info = os.fstat(handle)
        if info.st_dev != device:
            raise OSError(errno.EXDEV, "another file system")
        if info.st_mode & 0o700 != 0o700:  # a test may leave a read-only folder
            os.chmod(f"/proc/self/fd/{handle}", stat.S_IMODE(info.st_mode) | 0o700)
        fd = os.open(f"/proc/self/fd/{handle}", os.O_RDONLY | os.O_DIRECTORY)
    finally:
        os.close(handle)
    try:
        _empty_dir(fd, device)
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=parent)


def remove_tree(path: Path) -> None:
    """Delete the folder `path`, as far as it can be. A link at `path` is left alone. A tree deeper than the recursion
    limit (about a thousand folders) stays, with its mark."""
    try:
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        _remove_dir(parent, path.name, os.lstat(path.name, dir_fd=parent).st_dev)
    except OSError:
        pass
    finally:
        os.close(parent)


def _ours(path: Path) -> os.stat_result | None:
    """lstat of `path` when it has our name and is a real folder of this user."""
    if not NAME.fullmatch(path.name):
        return None
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return info if stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() else None


def sweep(root: Path) -> None:
    """Delete what killed runs left in `root`."""
    try:
        paths = list(root.iterdir())
    except OSError:
        return
    for path in paths:
        info = _ours(path)
        if info is None:
            continue
        mark = _read_mark(path)
        if mark is None:
            if time.time() - info.st_mtime > UNMARKED_AGE:  # noqa: TID251  compared with a file time
                with contextlib.suppress(OSError):
                    os.rmdir(path)  # only an empty folder goes
        elif not _running(mark) and not _used_by_a_process(path):
            remove_tree(path)


def _memory_runs(root: Path) -> int:
    count = 0
    for path in root.iterdir():
        if _ours(path) is not None:
            mark = _read_mark(path)
            count += mark is not None and _running(mark)
    return count


def _available(meminfo: str) -> int:
    for line in Path(meminfo).read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024
    raise ValueError("no MemAvailable")


def _memory_refusal(root: Path, env: Mapping[str, str]) -> str | None:
    """Why this run must not use memory, or None."""
    try:
        runs = _memory_runs(root)
        need = RESERVE + RUN_CAP * (runs + 1)
        available = _available(env.get("TEST_TMP_MEMINFO") or "/proc/meminfo")
        space = os.statvfs(root)
    except (OSError, ValueError, IndexError):
        return f"{root} or the memory figures cannot be read"
    if available < need:
        return f"{available / GIB:.1f} GB of memory available, {need / GIB:.0f} GB needed with {runs} other run(s)"
    if space.f_bavail * space.f_frsize < RUN_CAP:
        return f"less than {RUN_CAP / GIB:.0f} GB free in {root}"
    return None


def _create(root: Path) -> Path:
    path = Path(tempfile.mkdtemp(prefix=PREFIX, dir=root))
    try:
        fd = os.open(path / MARK, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            owner = f"{os.getpid()} {_start_time(os.getpid())} {_namespace()}"
            os.write(fd, f"{MAGIC}\n{_boot_id()}\n{owner}\n".encode())
        finally:
            os.close(fd)
    except OSError:
        remove_tree(path)
        raise
    return path


def make(env: Mapping[str, str]) -> tuple[Path, str]:
    """Sweep, then create and mark a folder. Returns it with the words that say where it is and why."""
    shm = Path(env.get("TEST_TMP_SHM_ROOT") or "/dev/shm")
    given = env.get("PREPUSH_TMP_BASE")
    disk = Path(given or env.get("TEST_TMP_DISK_ROOT") or "/tmp").resolve()
    for root in (shm, disk):
        sweep(root)
    if env.get("CI") and not env.get("TEST_TMP_CI_MEMORY"):
        reason = "CI"
    elif given:
        reason = "PREPUSH_TMP_BASE is set"
    else:
        try:
            # One run at a time looks and creates, so runs that start together do not all take the same free memory.
            lock = os.open(shm / f".{PREFIX}lock-{os.getuid()}", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX)
                refusal = _memory_refusal(shm, env)
                if refusal is None:
                    return _create(shm), "in memory"
                reason = refusal
            finally:
                os.close(lock)
        except OSError:
            reason = f"{shm} cannot be used"
    return _create(disk), f"on disk ({reason})"


@contextlib.contextmanager
def folder(env: Mapping[str, str] | None = None) -> Iterator[Path]:
    """A temp folder for one run, deleted on the way out."""
    path, where = make(os.environ if env is None else env)
    try:
        print(f"tmpfolder: temp folder {where}: {path}", file=sys.stderr, flush=True)
        yield path
    finally:
        remove_tree(path)


def _descendants() -> dict[int, str]:
    """pid -> start time of every live process below this one."""
    children: dict[int, list[int]] = {}
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            parent = int((proc / "stat").read_bytes().rsplit(b")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            continue
        children.setdefault(parent, []).append(int(proc.name))
    found: dict[int, str] = {}
    todo = [os.getpid()]
    while todo:
        for pid in children.get(todo.pop(), []):
            todo.append(pid)
            start = _start_time(pid)
            if start is not None:
                found[pid] = start
    return found


def _reap(statuses: dict[int, int]) -> None:
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
            return
        statuses[pid] = status


def _stop_all(grace: float, statuses: dict[int, int]) -> None:
    """TERM every process below this one, KILL what is still there after `grace` seconds, and wait for them."""
    for signum, seconds in ((signal.SIGTERM, grace), (signal.SIGKILL, 10.0)):
        told: set[int] = set()
        deadline = time.monotonic() + seconds  # noqa: TID251  a real time limit
        while True:
            _reap(statuses)
            alive = _descendants()
            if not alive:
                return
            for pid, start in alive.items():
                if pid not in told and _start_time(pid) == start:
                    told.add(pid)
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.kill(pid, signum)
            if time.monotonic() > deadline:  # noqa: TID251
                break
            time.sleep(0.05)  # noqa: TID251


def main(argv: list[str]) -> int:
    if not argv:
        print("usage: tmpfolder.py CMD [ARGS...]", file=sys.stderr)
        return 2
    received: list[int] = []
    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        if signum == signal.SIGTERM or signal.getsignal(signum) != signal.SIG_IGN:  # nohup stays in force
            signal.signal(signum, lambda number, _frame: received.append(number))
    # Orphans of the command become our children, so that none of them escapes the stop below.
    with contextlib.suppress(OSError, AttributeError):
        ctypes.CDLL(None, use_errno=True).prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0)
    grace = float(os.environ.get("TEST_TMP_GRACE") or 10)
    statuses: dict[int, int] = {}
    code = 127
    with folder() as path:
        if not received:
            command = [arg.replace("@TMP@", str(path)) for arg in argv]
            child = os.posix_spawnp(command[0], command, os.environ, setsigdef=[signal.SIGPIPE])
            while child not in statuses and not received:
                _reap(statuses)
                time.sleep(0.05)  # noqa: TID251  a signal ends the wait at most this late
            _stop_all(grace, statuses)
            if child in statuses:
                code = os.waitstatus_to_exitcode(statuses[child])
    if received:
        signal.signal(received[0], signal.SIG_DFL)
        os.kill(os.getpid(), received[0])
    return 128 - code if code < 0 else code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
