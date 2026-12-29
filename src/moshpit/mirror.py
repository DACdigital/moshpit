"""The moshpit-owned push mirror: a bare repo per project under `<data dir>/mirrors/`, which agents cannot write.

This module makes the mirror, checks it on every open, and holds its locks. It does not read the DB, the agent clone
or any config; the caller passes the data dir, the project id and the main branch name. Git runs only through
`gitsafe` (mirror mode), which checks the path again.

Files (all under `<data dir>/mirrors/`, a 0700 dir):
- `<id>.git`    the bare repo, 0700, with a fixed config and no hooks dir;
- `<id>.check`  JSON `{config_sha256, main_branch}`: what the mirror must still look like;
- `<id>.lock`   the file lock. It lives outside the mirror dir on purpose (the dir is bound read-only into a sandbox
                during a sync, and `flock` works on a read-only fd);
- `<id>.push.lock`  the push lock: one push (later also a remote branch delete) of the project at a time.

Lock order, always: the push lock, then the flock (`locks`). A setup, an import or a fetch can hold either for minutes.
So nobody may wait for one while holding `REPO_LOCK`, which every project shares, or a DB transaction: that would stop
the merges and plan writes of all projects. `locks` and `push_lock` do not take `REPO_LOCK`.

A refusal is a `MirrorUnavailable` with a fixed `category` and a fixed text. The text never holds a path; callers use
the category and never parse text. Every public function runs under `refusals`, so no other error leaves it (an
exception raised by the body of `locks` or `opened` is the caller's own and passes through).
"""

import errno
import fcntl
import hashlib
import logging
import json
import os
import re
import shutil
import stat
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from moshpit import branchname, gitsafe, sandbox

LOCK_POLL_S = 0.1  # how often a wait that a stop can end looks at the lock

# The one config a mirror has. `check` compares the file with its hash, so a changed config (a filter, a hook path, an
# include, a remote) refuses the mirror.
CONFIG = (b"[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = true\n\tlogallrefupdates = true\n"
          b"[gc]\n\tauto = 0\n")
CONFIG_SHA256 = hashlib.sha256(CONFIG).hexdigest()

MESSAGES = {
    "bad_project_id": "the project id is not allowed in a mirror path",
    "bad_main_branch": "the main branch name is not allowed: each part must start with a letter or digit",
    "missing": "the project has no mirror",
    "symlink": "the mirror or a file of it is a symlink",
    "owner_or_mode": "the mirror has the wrong owner or mode",
    "config_hash": "the mirror config or its check file does not match",
    "main_branch_changed": "the project's main branch is not the one the mirror was made for",
    "commondir": "the mirror has a commondir file",
    "alternates": "the mirror has an alternates file",
    "grafts": "the mirror has a grafts file",
    "shallow": "the mirror has a shallow file",
    "attributes": "the mirror has an attributes file",
    "replace": "the mirror has a replace ref",
    "unreadable": "the mirror or a file of it cannot be read",
    "exists": "the project already has a mirror",
    "leftover_tmp": "an unfinished mirror build is in the way",
    "path_overlap": "the data dir and the project repo overlap",
    "task_main_branch": "the main branch must not be named task or be under task/: those names are for task branches",
    "long_main_branch": f"the main branch name is longer than {branchname.MAX_LENGTH} characters",
    "nested": "this mirror is already open in this thread",
    "host_key": "the forge host key is not trusted or the host key line is not allowed",
    "bad_remote": "the remote URL is not allowed",
    "bad_ref": "only a task branch may be pushed",
    "plan_is_main": "the plan branch would be the project's main branch, which moshpit never pushes",
    "missing_ref": "the mirror has no such task branch",
    "moved": "the task branch in the mirror is not at the commit to push",
    "no_server_main": "the main branch could not be found on the server",
    "remote_failed": "the remote call failed",
    "bad_path": gitsafe.SshPathRefused.TEXT,
    "bad_key": gitsafe.KeyFileRefused.TEXT,
    "bad_timeout": "the time limit must be a positive number of seconds",
    "git_failed": "git could not be run here, or it ran over a limit",
    "git_too_old": "git on this host is too old for moshpit, or its version cannot be read",
    "no_sandbox": "the project repo cannot be read: moshpit cannot make a sandbox here (the Home page says why)",
    "push_keys": "a push key in integrations.yaml cannot be told, so the project repo is not read",
    "agent_repo": "the project repo is not one that moshpit can read",
    "no_branch": "no commit could be read on the main branch of the project repo",
    "main_set": "the mirror already has a main branch",
    "import_failed": "the commit could not be imported from the project repo",
    "stopped": "moshpit is stopping",
    "too_large": gitsafe.PackTooLarge.TEXT,
    "not_waiting": "no commit waits for confirmation",
    "not_recorded": "the audit log could not be written: run the same command again",
    "main_not_recorded": "main is set but the audit log could not be written: run the same command again to record it",
    "sha_mismatch": "that sha is not the one that waits for confirmation",
    "bad_task_id": "the task id is not allowed in a branch name",
    "no_main": "the mirror has no main branch yet",
    "main_pending": "a new main branch waits for a person's confirmation",
    "no_task_branch": "no commit could be read on the task branch of the project repo",
    "not_fast_forward": "the task branch was rewritten: it does not contain the commit the mirror holds",
    "no_common_history": "the task branch shares no history with the main branch",
}
# The category of each runner error that has one of its own, the base class last. MirrorRefused carries its own.
_RUNNER = ((gitsafe.SshPathRefused, "bad_path"), (gitsafe.KeyFileRefused, "bad_key"),
           (gitsafe.HostKeyNotTrusted, "host_key"), (gitsafe.GitTooOld, "git_too_old"),
           (gitsafe.RunnerError, "git_failed"))

log = logging.getLogger(__name__)

_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_SMALL = 4096  # the config and the check file are tiny; a bigger one is not ours
_open = threading.local()  # the lock files this thread holds, as (device, inode)


def _time_limit_ok(timeout: object) -> bool:
    """A time limit for a git call that leaves or enters the mirror: a positive, finite number of seconds."""
    return not isinstance(timeout, bool) and isinstance(timeout, (int, float)) and 0 < timeout < float("inf")


class MirrorUnavailable(Exception):
    """The mirror may not be used (or made). `state` is `missing` or `refused`; `category` is a key of MESSAGES."""

    def __init__(self, category: str, why: str | None = None):
        self.message = why or MESSAGES[category]  # `why` is moshpit's own text, never git's or a path
        super().__init__(self.message)
        self.category = category
        self.state = "missing" if category == "missing" else "refused"


@contextmanager
def refusals(kind: type[MirrorUnavailable] = MirrorUnavailable) -> Iterator[None]:
    """Every failure inside leaves as a `kind` with a fixed category, never with the error's own text (it may name a
    host path). The one mapping of both sides of the mirror; an error with no category of its own is `unreadable`."""
    try:
        yield
    except MirrorUnavailable:
        raise
    except gitsafe.MirrorRefused as e:
        raise kind(e.category if e.category in MESSAGES else "unreadable") from None
    except Exception as e:
        log.warning("mirror failure: %s", type(e).__name__)  # the type only: the text may name a host path
        raise kind(next((c for cls, c in _RUNNER if isinstance(e, cls)), "unreadable")) from None


@dataclass(frozen=True)
class Status:
    state: str  # ok | refused | missing
    category: str | None


def _project_id(pid: str) -> str:
    if not isinstance(pid, str) or not _ID.match(pid):
        raise MirrorUnavailable("bad_project_id")
    return pid


_WHY = {"long": "long_main_branch", "task": "task_main_branch"}


def _branch(name: str) -> str:
    why = branchname.refusal(name)
    if why is not None:
        raise MirrorUnavailable(_WHY.get(why, "bad_main_branch"))
    return name


def _data(data_dir: Path | str) -> Path:
    p = Path(data_dir)
    if not p.is_absolute():
        raise MirrorUnavailable("unreadable")
    return p


@refusals()
def mirror_path(data_dir: Path | str, pid: str) -> Path:
    return _data(data_dir) / "mirrors" / f"{_project_id(pid)}.git"


@refusals()
def lock_path(data_dir: Path | str, pid: str) -> Path:
    return _data(data_dir) / "mirrors" / f"{_project_id(pid)}.lock"


def _check_path(data_dir: Path | str, pid: str) -> Path:
    return _data(data_dir) / "mirrors" / f"{_project_id(pid)}.check"


def _read_small(path: Path, absent: str) -> bytes:
    """A regular file's bytes, opened without following a symlink. `absent` is the category when it is not there."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        raise MirrorUnavailable(absent) from None
    except OSError as e:
        raise MirrorUnavailable("symlink" if e.errno == errno.ELOOP else "unreadable") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise MirrorUnavailable("unreadable")
        data = os.read(fd, _SMALL + 1)
    except OSError:
        raise MirrorUnavailable("unreadable") from None
    finally:
        os.close(fd)
    if len(data) > _SMALL:
        raise MirrorUnavailable("unreadable")
    return data


@refusals()
def _check(data_dir: Path | str, pid: str, main_branch: str) -> Path:
    """The mirror path when every check passes. Raises MirrorUnavailable. Callers that need the answer to stay true
    for a while hold `locks` (see `opened`)."""
    m = mirror_path(data_dir, pid)
    _branch(main_branch)
    gitsafe.check_mirror(m)
    if hashlib.sha256(_read_small(m / "config", "config_hash")).hexdigest() != CONFIG_SHA256:
        raise MirrorUnavailable("config_hash")
    raw = _read_small(_check_path(data_dir, pid), "config_hash")
    try:
        doc = json.loads(raw.decode("utf-8"))
        recorded_hash, recorded_main = doc["config_sha256"], doc["main_branch"]
    except (UnicodeDecodeError, ValueError, KeyError, TypeError):
        raise MirrorUnavailable("unreadable") from None
    if not isinstance(recorded_hash, str) or not isinstance(recorded_main, str):
        raise MirrorUnavailable("unreadable")
    if recorded_main != main_branch:
        raise MirrorUnavailable("main_branch_changed")
    if recorded_hash != CONFIG_SHA256 or _read_small(m / "HEAD", "config_hash") != _head(main_branch):
        raise MirrorUnavailable("config_hash")
    return m


def _head(main_branch: str) -> bytes:
    return f"ref: refs/heads/{main_branch}\n".encode()


def status(data_dir: Path | str, pid: str, main_branch: str) -> Status:
    """The recorded state of the mirror: `ok`, `missing`, or `refused` with the category. Never raises for a mirror
    problem, takes no lock and starts no git."""
    try:
        _check(data_dir, pid, main_branch)
    except MirrorUnavailable as e:
        return Status(e.state, e.category)
    return Status("ok", None)


def _held() -> set[tuple[int, int]]:
    if not hasattr(_open, "files"):
        _open.files = set()
    return _open.files


def _wait_for(fd: int) -> None:
    """Take the lock. Under `sandbox.stoppable` the wait ends with the stop."""
    stop = sandbox.stop_event()
    if stop is None:
        return fcntl.flock(fd, fcntl.LOCK_EX)
    while True:
        try:
            return fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if stop.wait(LOCK_POLL_S):
                raise MirrorUnavailable("stopped") from None


def _flock(path: Path) -> tuple[int, tuple[int, int]]:
    """The open and locked lock file, and which file it is. A second lock of one file in one thread would wait for
    itself for ever: it is refused."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except FileNotFoundError:
        raise MirrorUnavailable("missing") from None
    except OSError as e:
        raise MirrorUnavailable("symlink" if e.errno == errno.ELOOP else "unreadable") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise MirrorUnavailable("owner_or_mode")
        which = (st.st_dev, st.st_ino)
        if which in _held():
            raise MirrorUnavailable("nested")
        os.fchmod(fd, 0o600)
        _wait_for(fd)
    except BaseException:
        os.close(fd)
        raise
    return fd, which


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    with refusals():
        fd, which = _flock(path)
    _held().add(which)
    try:
        yield
    finally:
        _held().discard(which)
        with refusals():
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


@contextmanager
def locks(data_dir: Path | str, pid: str) -> Iterator[None]:
    """The file lock of the project's mirror, against other threads and other processes; released also on an exception.
    The caller holds no `REPO_LOCK` and no DB transaction. The mirrors dir must exist (`create` makes it). One thread
    cannot open the same mirror twice."""
    path = lock_path(data_dir, pid)
    with _file_lock(path):
        yield


@contextmanager
def push_lock(data_dir: Path | str, pid: str) -> Iterator[None]:
    """The project's push lock; released also on an exception. It is the outermost lock: `locks` is taken inside it,
    and a thread that already holds a mirror or push lock is refused (`nested`). The caller holds no `REPO_LOCK` and
    no DB transaction."""
    path = lock_path(data_dir, pid).with_suffix(".push.lock")
    if _held():
        raise MirrorUnavailable("nested")
    with _file_lock(path):
        yield


@contextmanager
def opened(data_dir: Path | str, pid: str, main_branch: str) -> Iterator[Path]:
    """Under the locks, check the mirror and give its path. This is how every later caller opens it."""
    with locks(data_dir, pid):
        yield _check(data_dir, pid, main_branch)


def _real_dir(p: Path) -> None:
    """Every part of `p` is a real directory (lstat, no symlink), the way `gitsafe.check_mirror` walks a path."""
    cur = Path(p.anchor)
    for part in p.parts[1:]:
        cur = cur / part
        try:
            mode = os.lstat(cur).st_mode
        except FileNotFoundError:
            raise MirrorUnavailable("missing") from None
        except OSError:
            raise MirrorUnavailable("unreadable") from None
        if stat.S_ISLNK(mode):
            raise MirrorUnavailable("symlink")
        if not stat.S_ISDIR(mode):
            raise MirrorUnavailable("unreadable")


def _ensure_mirrors_dir(data: Path) -> Path:
    """The mirrors dir, made if absent. One that is already there must be what `check_mirror` will accept: refusing
    here keeps `create` from building through a symlink, or a mirror that no later open would take."""
    mirrors = data / "mirrors"
    try:
        if not os.path.lexists(mirrors):
            with suppress(FileExistsError):  # another project made it just now: checked below like any other
                os.mkdir(mirrors, 0o700)
                os.chmod(mirrors, 0o700)  # the umask may have narrowed the mode; never widened it
        st = os.lstat(mirrors)
    except OSError:
        raise MirrorUnavailable("unreadable") from None  # an OSError text names a path
    if stat.S_ISLNK(st.st_mode):
        raise MirrorUnavailable("symlink")
    if not stat.S_ISDIR(st.st_mode):
        raise MirrorUnavailable("unreadable")
    if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
        raise MirrorUnavailable("owner_or_mode")
    return mirrors


def _write_new(path: Path, content: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, content)
    finally:
        os.close(fd)


@refusals()
def create(data_dir: Path | str, pid: str, main_branch: str, *, repo_path: Path | str | None) -> Path:
    """Make the mirror: an empty bare repo, built by hand (no `git init`, so no template hooks) in a tmp dir, then
    renamed. Refuses when the mirror exists, when a tmp build is left over, and when the data dir and `repo_path` (the
    agent clone) lie inside each other: the clone's own paths must never reach the data dir. A caller with no clone
    writes out `repo_path=None`. Returns the path."""
    final = mirror_path(data_dir, pid)
    _branch(main_branch)
    data = _data(data_dir)
    _real_dir(data)
    if repo_path is not None:
        d, r = data.resolve(), Path(repo_path).resolve()
        if d == r or d.is_relative_to(r) or r.is_relative_to(d):
            raise MirrorUnavailable("path_overlap")
    mirrors = _ensure_mirrors_dir(data)
    tmp = mirrors / f"{pid}.git.tmp"
    check = _check_path(data, pid)
    check_tmp = mirrors / f"{pid}.check.tmp"
    with locks(data, pid):
        if os.path.lexists(final):
            raise MirrorUnavailable("exists")
        if os.path.lexists(tmp):
            raise MirrorUnavailable("leftover_tmp")
        try:
            os.mkdir(tmp, 0o700)
            os.chmod(tmp, 0o700)
            for sub in ("objects", "objects/info", "objects/pack", "refs", "refs/heads", "refs/tags"):
                os.mkdir(tmp / sub, 0o700)
            _write_new(tmp / "config", CONFIG)
            _write_new(tmp / "HEAD", _head(main_branch))
            if os.path.lexists(check_tmp):
                os.unlink(check_tmp)  # ours, left by a crash: the build is under the lock
            _write_new(check_tmp, json.dumps({"config_sha256": CONFIG_SHA256, "main_branch": main_branch}).encode())
            os.replace(check_tmp, check)  # a `.check` with no mirror is only a note: it is replaced here
            os.rename(tmp, final)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            with suppress(OSError):
                os.unlink(check_tmp)
            raise
    return final
