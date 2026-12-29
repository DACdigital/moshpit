"""The mirror's network side: the pinned host key of a project, `ls-remote` and the push of one task branch.

All git runs through `gitsafe.run_remote` (fixed env, the one pinned ssh, the deploy key only). This module adds:
- `trust_host`: writes `<data dir>/known_hosts/<project id>`, moshpit's own file. It reads and writes nothing else:
  no user ssh folder, no ssh config. A human confirms a host key by its fingerprint; the confirmation is bound to the
  key line, so a different key cannot ride on an earlier "yes".
- `ls_remote`, `push_ref` and `push_plan_ref`: allow lists for the remote URL and the ref. A push sends exactly one
  branch, `refs/heads/task/<id>` or `refs/heads/plan/<n>` (never the project's main), as the commit sha the caller names
  and the mirror holds, never forced, never a delete. Which project may push, to which remote, and the flag that
  switches it on are the caller's rules (`integrations/task_push.py`, `integrations/plan_push.py`).
- `server_main`: the server's main, and the newest commit of it that the mirror has.
- `check_access` and `fetch_main`: the server's side of `mirror setup`.
- `check_ready`, `contains` and `count_ahead`: what a push asks the mirror first. No network.
- `pushed_sha` and `set_pushed`: what moshpit last saw on the remote, kept in the mirror. No network.

moshpit never reads the key file: its path goes to ssh and nowhere else. A failure is a fixed text plus the exit code
and a short hash of git's output; the output itself, the URL, the key path and the data dir are never in an error or a
log line. Nothing here reads the process environment.
"""

import base64
import hashlib
import logging
import os
import re
import stat
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import NamedTuple

from moshpit import branchname, gitsafe, mirror, mirror_import
from moshpit.mirror import _data, _project_id, _read_small, _real_dir
from moshpit.mirror_import import HOLDING

log = logging.getLogger(__name__)

TIMEOUT_S = 300  # one network call; the runner kills git when it is over

_HOST = re.compile(r"(?:[A-Za-z0-9][A-Za-z0-9.-]{0,252}|\[[A-Za-z0-9][A-Za-z0-9.-]{0,252}\]:[0-9]{1,5})\Z")
_KEY_TYPES = ("ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521", "ssh-rsa")
_SSH_URL = re.compile(r"ssh://(?:[A-Za-z0-9_.-]+@)?[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]{1,5})?/[A-Za-z0-9_./~-]+\Z")
_SCP_URL = re.compile(r"[A-Za-z0-9_.-]+@[A-Za-z0-9][A-Za-z0-9.-]*:[A-Za-z0-9_][A-Za-z0-9_./-]*\Z")
_FILE_URL = re.compile(r"file:///[A-Za-z0-9_./+-]+\Z")  # the test seam only
_SSH_HOST = re.compile(r"ssh://(?:[^@/]+@)?(?P<host>[^:/@]+)(?::(?P<port>[0-9]+))?/")
_SCP_HOST = re.compile(r"[^@/:]+@(?P<host>[^:/]+):(?P<port>)")
_TASK_REF = re.compile(r"refs/heads/task/[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_PLAN_REF = re.compile(rf"refs/heads/{branchname.PLAN}\Z")
_SHA = re.compile(r"[0-9a-f]{40}\Z")
# What moshpit saw on a server, as refs of the mirror. Each name has a hash of the server's address: what one server has
# says nothing about another. The same server under another address counts as a new one.
SEEN = "refs/moshpit/seen/"  # + `<hash>/main`: the last main seen there that the mirror has
PUSHED = "refs/moshpit/pushed/"  # + `<hash>/task/<id>`: the commit last seen there


class RemoteUnavailable(mirror.MirrorUnavailable):
    """A remote-side refusal: same shape as `MirrorUnavailable` (`category`, `state`, text from its MESSAGES)."""


class RemoteFailed(RemoteUnavailable):
    """The remote call ran and failed (or timed out). `exit_code` is None for a timeout; `output_hash` is 8 hex
    characters of a hash of what git printed, to tell failures apart without keeping the text."""

    def __init__(self, exit_code: int | None, output_hash: str):
        super().__init__("remote_failed")
        self.exit_code = exit_code
        self.output_hash = output_hash


@mirror.refusals(RemoteUnavailable)
def known_hosts_path(data_dir: Path | str, pid: str) -> Path:
    return _data(data_dir) / "known_hosts" / _project_id(pid)


@mirror.refusals(RemoteUnavailable)
def host_key_fingerprint(line: str) -> str:
    """`SHA256:...` of the key in one known_hosts line, as ssh shows it. Allowed: exactly `host keytype base64`, one
    plain host (a name or `[name]:port`: no wildcard, list, negation, hash or marker), a known key type, and a blob
    that says the same type. Raises MirrorUnavailable(host_key)."""
    bad = RemoteUnavailable("host_key")
    if not isinstance(line, str) or "\0" in line or "\r" in line:
        raise bad
    text = line[:-1] if line.endswith("\n") else line
    parts = text.split(" ")
    if "\n" in text or len(parts) != 3 or not all(parts):
        raise bad
    host, keytype, b64 = parts
    if not _HOST.match(host) or keytype not in _KEY_TYPES:
        raise bad
    try:
        blob = base64.b64decode(b64, validate=True)
    except ValueError:
        raise bad from None
    n = int.from_bytes(blob[:4], "big")
    if len(blob) < 4 + n + 4 or blob[4:4 + n] != keytype.encode():
        raise bad
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


@mirror.refusals(RemoteUnavailable)
def remote_host(remote: str) -> tuple[str, int]:
    """The host (lower case, as ssh looks it up) and port of an ssh or scp remote. Raises RemoteUnavailable(bad_remote)
    for anything else."""
    _remote_ok(remote)
    m = _SSH_HOST.match(remote) or _SCP_HOST.match(remote)
    port = int(m.group("port") or 22) if m else 0
    if not m or not 0 < port < 65536:
        raise RemoteUnavailable("bad_remote")
    return m.group("host").lower(), port


def _known_name(host: str, port: int) -> str:
    """The name of a server in a known_hosts line."""
    return host if port == 22 else f"[{host}]:{port}"


@mirror.refusals(RemoteUnavailable)
def scan_host_key(host: str, port: int) -> str:
    """The known_hosts line of the key `host`:`port` offers: ed25519 first, then ecdsa, then rsa. It is only what the
    other end claims; `trust_host` needs the person's confirmation. Raises RemoteUnavailable: host_key when no usable
    key came back, and the runner's category when the scan cannot run."""
    out = gitsafe.scan_host_keys(host, port)
    name = _known_name(host, port)
    found: dict[str, str] = {}
    for line in out.splitlines():
        parts = line.split(" ")
        if len(parts) == 3 and parts[0] == name:
            found.setdefault(parts[1], line)
    for keytype in _KEY_TYPES:
        if keytype in found:
            return found[keytype]
    raise RemoteUnavailable("host_key")


@mirror.refusals(RemoteUnavailable)
def pinned_host_key(data_dir: Path | str, pid: str) -> tuple[str, str | None] | None:
    """What is pinned for the project: None when there is no file, else `(host, fingerprint)`. A file that cannot be
    read as one key line gives `("", None)`: something is there, so it is never replaced without a second yes."""
    path = known_hosts_path(data_dir, pid)
    if not os.path.lexists(path):
        return None
    try:
        line = _read_small(path, "host_key").decode("ascii").removesuffix("\n")
        return line.split(" ")[0], host_key_fingerprint(line)
    except (mirror.MirrorUnavailable, UnicodeDecodeError):
        return "", None


def _known_hosts_dir(data: Path, *, make: bool) -> Path:
    d = data / "known_hosts"
    try:
        if make and not os.path.lexists(d):
            with suppress(FileExistsError):  # another project made it just now: checked below like any other
                os.mkdir(d, 0o700)
                os.chmod(d, 0o700)
        st = os.lstat(d)
    except OSError:
        raise RemoteUnavailable("host_key") from None
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
        raise RemoteUnavailable("host_key")
    return d


@mirror.refusals(RemoteUnavailable)
def trust_host(data_dir: Path | str, pid: str, host_key_line: str, *, confirmed_fingerprint: str) -> str:
    """Write the project's pinned known_hosts file (0600, replaced atomically; a symlink at its path is replaced, never
    followed). `confirmed_fingerprint` is what the human saw and said yes to; it must equal the key line's own
    fingerprint, which is returned. Writes nothing otherwise."""
    _project_id(pid)
    fingerprint = host_key_fingerprint(host_key_line)
    if confirmed_fingerprint != fingerprint:
        raise RemoteUnavailable("host_key")
    data = _data(data_dir)
    _real_dir(data)
    kh_dir = _known_hosts_dir(data, make=True)
    final = kh_dir / pid
    tmp = kh_dir / f"{pid}.tmp-{os.urandom(6).hex()}"
    text = (host_key_line[:-1] if host_key_line.endswith("\n") else host_key_line) + "\n"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, text.encode())
        finally:
            os.close(fd)
        os.replace(tmp, final)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise RemoteUnavailable("host_key") from None  # an OSError text names a path
    return fingerprint


def _remote_ok(remote: str) -> str:
    if (not isinstance(remote, str) or ".." in remote
            or not (_SSH_URL.match(remote) or _SCP_URL.match(remote)
                    or ("file" in gitsafe.EXTRA_PROTOCOLS and _FILE_URL.match(remote)))):
        raise RemoteUnavailable("bad_remote")
    return remote


def _timeout_ok(timeout: float) -> None:
    """The runner refuses a bad limit as it refuses a bad argument, so it is named here, before the URL is."""
    if not mirror._time_limit_ok(timeout):
        raise RemoteUnavailable("bad_timeout")


def _ref_ok(ref: str) -> str:
    if not isinstance(ref, str) or not _TASK_REF.match(ref):
        raise RemoteUnavailable("bad_ref")
    return ref


@mirror.refusals(RemoteUnavailable)
def plan_ref(number: int, main_branch: str) -> str:
    """`refs/heads/plan/<number>`, the branch of a plan pull request. Refused when it would be the project's main."""
    name = branchname.plan_branch(number)
    if name is None:
        raise RemoteUnavailable("bad_ref")
    if name == main_branch:
        raise RemoteUnavailable("plan_is_main")
    return f"refs/heads/{name}"


@mirror.refusals(RemoteUnavailable)
def known_hosts_file(data_dir: Path | str, pid: str) -> Path:
    """`known_hosts_path`, after a check of its folder: a real 0700 folder of this user."""
    path = known_hosts_path(data_dir, pid)
    _known_hosts_dir(_data(data_dir), make=False)
    return path


def _run(m: Path, args: Sequence[str], refs: Sequence[str], key: Path | str, known_hosts: Path,
         timeout: float) -> str:
    try:
        r = gitsafe.run_remote(m, *args, refs=refs, key=key, known_hosts=known_hosts, timeout=timeout)
    except gitsafe.ArgRefused:  # the ref is checked above and the pattern is fixed: it is the URL that was refused
        raise RemoteUnavailable("bad_remote") from None
    except (gitsafe.RunnerTimeout, gitsafe.OutputTooLarge):  # a limit of the runner: fixed text, no argv in it
        log.warning("mirror remote call hit a runner limit")
        raise RemoteFailed(None, "00000000") from None
    if r.returncode != 0:
        digest = hashlib.sha256(((r.stderr or "") + (r.stdout or "")).encode("utf-8", "replace")).hexdigest()[:8]
        log.warning("mirror remote call failed: exit=%s output=%s", r.returncode, digest)
        raise RemoteFailed(r.returncode, digest)
    return r.stdout


def _verified_mirror(data_dir: Path | str, pid: str, main_branch: str) -> Path:
    with mirror.opened(data_dir, pid, main_branch) as m:
        return m


@mirror.refusals(RemoteUnavailable)
def ls_remote(data_dir: Path | str, pid: str, main_branch: str, *, remote: str, key: Path | str,
              timeout: float = TIMEOUT_S) -> dict[str, str]:
    """The remote's task branches: `{refs/heads/task/<id>: sha}`. Nothing else the remote advertises is returned."""
    _timeout_ok(timeout)
    _remote_ok(remote)
    kh = known_hosts_file(data_dir, pid)
    m = _verified_mirror(data_dir, pid, main_branch)
    out = _run(m, ("ls-remote", "--refs"), [remote, "refs/heads/task/*"], key, kh, timeout)
    found: dict[str, str] = {}
    for line in out.splitlines():
        sha, _, ref = line.partition("\t")
        if _SHA.match(sha) and _TASK_REF.match(ref):
            found[ref] = sha
    return found


FORGE = "refs/moshpit/forge/main"  # the forge's main as last fetched: a scratch ref, deleted by the caller


@mirror.refusals(RemoteUnavailable)
def check_host_key(data_dir: Path | str, pid: str, remote: str | None = None) -> None:
    """Refuses a host key that no person confirmed, and with `remote` also one that is not for its host and port."""
    gitsafe.check_known_hosts(known_hosts_file(data_dir, pid))
    if remote is not None and (pinned_host_key(data_dir, pid) or ("",))[0] != _known_name(*remote_host(remote)):
        raise RemoteUnavailable("host_key")


@mirror.refusals(RemoteUnavailable)
def check_main(data_dir: Path | str, pid: str, main_branch: str) -> None:
    """Refuses a mirror that cannot be used or has no main yet, as it is now: takes no lock, so it can show a state but
    not guard a push (`check_ready` does)."""
    state = mirror.status(data_dir, pid, main_branch)
    if state.category:
        raise RemoteUnavailable(state.category)
    if _value(mirror.mirror_path(data_dir, pid), f"refs/heads/{main_branch}") is None:
        raise RemoteUnavailable("no_main")


@mirror.refusals(RemoteUnavailable)
def check_access(data_dir: Path | str, pid: str, key: Path | str) -> None:
    """Refuses, before anything is made, a host key that no person confirmed or a key ssh cannot be given."""
    check_host_key(data_dir, pid)
    gitsafe.check_key_file(key)


@mirror.refusals(RemoteUnavailable)
def fetch_main(data_dir: Path | str, pid: str, main_branch: str, *, remote: str, key: Path | str,
               timeout: float = TIMEOUT_S) -> str:
    """Fetch the forge's `main_branch` into the mirror and return its sha. Every object is checked. The mirror stays
    locked for the whole call, so two runs cannot mix their answers. The sha is recorded as the last main seen on this
    server, the record `server_main` reads."""
    _timeout_ok(timeout)
    _remote_ok(remote)
    kh = known_hosts_file(data_dir, pid)
    with mirror.opened(data_dir, pid, main_branch) as m:
        mirror_import.drop_leftovers(m)  # a crash can leave the ref's lock, or a partial pack
        gitsafe.run_mirror(m, "update-ref", "-d", FORGE)  # a left-over one could refuse the fetch
        _run(m, ("fetch", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules", "--no-auto-gc",
                 "--no-auto-maintenance"), [remote, f"refs/heads/{main_branch}:{FORGE}"], key, kh, timeout)
        sha = gitsafe.run_mirror(m, "rev-parse", "--verify", "--quiet", refs=[f"{FORGE}^{{commit}}"]).stdout.strip()
        gitsafe.run_mirror(m, "update-ref", "-d", FORGE)  # the objects stay; the sha is all the caller needs
        if not _SHA.match(sha):
            raise RemoteUnavailable("no_server_main")
        if gitsafe.run_mirror(m, "update-ref", _seen_ref(remote), sha).returncode != 0:
            raise RemoteUnavailable("git_failed")
        return sha


def _value(m: Path, ref: str) -> str | None:
    r = gitsafe.run_mirror(m, "rev-parse", "--verify", "--quiet", refs=[f"{ref}^{{commit}}"])
    sha = r.stdout.strip()
    return sha if r.returncode == 0 and _SHA.match(sha) else None


def _is_ancestor(m: Path, older: str, sha: str) -> bool:
    return bool(_SHA.match(older)) and gitsafe.run_mirror(m, "merge-base", "--is-ancestor", older, sha).returncode == 0


def push_ref(data_dir: Path | str, pid: str, main_branch: str, *, remote: str, key: Path | str, ref: str, sha: str,
             timeout: float = TIMEOUT_S, last_check: Callable[[], None] | None = None) -> None:
    """Push the commit `sha` to `remote` as `ref` (only `refs/heads/task/<id>`). The mirror's `ref` must be at `sha`,
    read under the mirror locks: a branch that moved on is refused (`moved`), and its next push sends the newer commit.
    The push itself runs after the locks are released. Right before it, with no lock left to wait for, `last_check`
    runs: what it raises stops the push and reaches the caller as it is. No `+`, no force, no delete: git refuses a non-fast-forward.
    The caller holds the project's push lock, and records a push that worked with `set_pushed`."""
    with mirror.refusals(RemoteUnavailable):
        _ref_ok(ref)
    _send(data_dir, pid, main_branch, ref, ref, remote=remote, key=key, sha=sha, timeout=timeout,
          last_check=last_check)


def push_plan_ref(data_dir: Path | str, pid: str, main_branch: str, *, remote: str, key: Path | str, number: int,
                  sha: str, timeout: float = TIMEOUT_S, last_check: Callable[[], None] | None = None) -> None:
    """`push_ref` for the plan branch: the commit `sha`, which `mirror_import.import_plan` brought, goes to `remote` as
    `refs/heads/plan/<number>`, never to the project's main."""
    ref = plan_ref(number, main_branch)
    _send(data_dir, pid, main_branch, _held_plan(ref), ref, remote=remote, key=key, sha=sha, timeout=timeout,
          last_check=last_check)


def _held_plan(ref: str) -> str:
    """Where the mirror keeps the commit of the plan branch `ref`."""
    return mirror_import.PLAN_HELD + ref.removeprefix("refs/heads/")


def _send(data_dir: Path | str, pid: str, main_branch: str, held_ref: str, ref: str, *, remote: str, key: Path | str,
          sha: str, timeout: float, last_check: Callable[[], None] | None) -> None:
    with mirror.refusals(RemoteUnavailable):
        _timeout_ok(timeout)
        _remote_ok(remote)
        kh = known_hosts_file(data_dir, pid)
        with mirror.opened(data_dir, pid, main_branch) as m:
            held = _value(m, held_ref)
        if held is None:
            raise RemoteUnavailable("missing_ref")
        if held != sha:
            raise RemoteUnavailable("moved")
    if last_check:
        last_check()
    with mirror.refusals(RemoteUnavailable):
        _run(m, ("push",), [remote, f"{sha}:{ref}"], key, kh, timeout)


@mirror.refusals(RemoteUnavailable)
def check_ready(data_dir: Path | str, pid: str, main_branch: str, *, ref: str, sha: str) -> Path:
    """The checked mirror, when a push of `sha` as `ref` may start: its main is set and none waits for a person
    (`no_main`, `main_pending`), and the task branch is at `sha` (`missing_ref`, `moved`). No network."""
    return _ready(data_dir, pid, main_branch, _ref_ok(ref), sha)


@mirror.refusals(RemoteUnavailable)
def check_plan_ready(data_dir: Path | str, pid: str, main_branch: str, *, number: int, sha: str) -> Path:
    """`check_ready` for the plan branch."""
    return _ready(data_dir, pid, main_branch, _held_plan(plan_ref(number, main_branch)), sha)


def _ready(data_dir: Path | str, pid: str, main_branch: str, held_ref: str, sha: str) -> Path:
    with mirror.opened(data_dir, pid, main_branch) as m:
        if _value(m, f"refs/heads/{main_branch}") is None:
            raise RemoteUnavailable("no_main")
        if _value(m, HOLDING) is not None:
            raise RemoteUnavailable("main_pending")
        held = _value(m, held_ref)
        if held is None:
            raise RemoteUnavailable("missing_ref")
        if held != sha:
            raise RemoteUnavailable("moved")
        return m


@mirror.refusals(RemoteUnavailable)
def plan_on_server(data_dir: Path | str, pid: str, main_branch: str, *, remote: str, key: Path | str, number: int,
                   timeout: float = TIMEOUT_S) -> str | None:
    """The commit the server has as the plan branch, or None."""
    _timeout_ok(timeout)
    _remote_ok(remote)
    ref = plan_ref(number, main_branch)
    kh = known_hosts_file(data_dir, pid)
    m = _verified_mirror(data_dir, pid, main_branch)
    out = _run(m, ("ls-remote", "--refs"), [remote, ref], key, kh, timeout)
    return next((s for s, _, name in (line.partition("\t") for line in out.split("\n"))
                 if name == ref and _SHA.match(s)), None)


@mirror.refusals(RemoteUnavailable)
def contains(data_dir: Path | str, pid: str, main_branch: str, *, sha: str, older: str) -> bool:
    """`older` is in the history of `sha`. False also when the mirror does not have `older`."""
    with mirror.opened(data_dir, pid, main_branch) as m:
        return _is_ancestor(m, older, sha)


@mirror.refusals(RemoteUnavailable)
def count_ahead(data_dir: Path | str, pid: str, main_branch: str, *, base: str | None, start: str | None,
                sha: str) -> int | None:
    """How many commits of main a push of `sha` carries: those of `start`, where the task began, that `base` lacks. None
    when it cannot be told: no base, no start, or a start that is not in the history of `sha`."""
    if base is None or start is None:
        return None
    with mirror.opened(data_dir, pid, main_branch) as m:
        if not _is_ancestor(m, start, sha):
            return None
        r = gitsafe.run_mirror(m, "log", "--format=%H", refs=[f"{base}..{start}"])
        return len(r.stdout.split()) if r.returncode == 0 else None


@mirror.refusals(RemoteUnavailable)
def adds_nothing(data_dir: Path | str, pid: str, main_branch: str, *, remote: str, start: str | None, sha: str) -> bool:
    """`sha` is in the history of `start`, where the task began, or of the server's main as last seen."""
    with mirror.opened(data_dir, pid, main_branch) as m:
        return any(old is not None and _is_ancestor(m, sha, old) for old in (start, _value(m, _seen_ref(remote))))


class ServerMain(NamedTuple):
    sha: str  # the server's main now
    base: str | None  # the same, when the mirror has that commit; else the last one seen on this server; else None


@mirror.refusals(RemoteUnavailable)
def server_main(data_dir: Path | str, pid: str, main_branch: str, *, remote: str, key: Path | str,
                timeout: float = TIMEOUT_S) -> ServerMain:
    """Ask the server for its main. `base` is a commit that was on the server's main, never the mirror's own main,
    which can be ahead of it. Nothing is fetched. A server that gives no main is refused (`no_server_main`)."""
    _timeout_ok(timeout)
    _remote_ok(remote)
    kh = known_hosts_file(data_dir, pid)
    m = _verified_mirror(data_dir, pid, main_branch)
    ref = f"refs/heads/{main_branch}"
    out = _run(m, ("ls-remote", "--refs"), [remote, ref], key, kh, timeout)
    sha = next((s for s, _, name in (line.partition("\t") for line in out.split("\n")) if name == ref), "")
    if not _SHA.match(sha):
        raise RemoteUnavailable("no_server_main")
    with mirror.opened(data_dir, pid, main_branch) as m:
        mirror_import.drop_leftovers(m)  # a crash can leave the lock of the ref written below
        if _value(m, sha) is None:
            return ServerMain(sha, _value(m, _seen_ref(remote)))
        if gitsafe.run_mirror(m, "update-ref", _seen_ref(remote), sha).returncode != 0:
            raise RemoteUnavailable("git_failed")
    return ServerMain(sha, sha)


def _server_id(remote: str) -> str:
    return hashlib.sha256(_remote_ok(remote).encode()).hexdigest()[:16]


def _seen_ref(remote: str) -> str:
    return f"{SEEN}{_server_id(remote)}/main"


def _pushed_ref(remote: str, ref: str) -> str:
    if not _PLAN_REF.match(ref):
        _ref_ok(ref)
    return f"{PUSHED}{_server_id(remote)}/{ref.removeprefix('refs/heads/')}"


@mirror.refusals(RemoteUnavailable)
def pushed_sha(data_dir: Path | str, pid: str, main_branch: str, *, remote: str, ref: str) -> str | None:
    """The commit moshpit last saw on `remote` as `ref`, or None. When it is set and `remote` has no such branch,
    someone deleted the branch there."""
    name = _pushed_ref(remote, ref)
    with mirror.opened(data_dir, pid, main_branch) as m:
        return _value(m, name)


@mirror.refusals(RemoteUnavailable)
def set_pushed(data_dir: Path | str, pid: str, main_branch: str, *, remote: str, ref: str, sha: str) -> None:
    """Record that `remote` has `sha` as `ref`. `sha` must be a commit the mirror has."""
    name = _pushed_ref(remote, ref)
    with mirror.opened(data_dir, pid, main_branch) as m:
        mirror_import.drop_leftovers(m)
        if _value(m, sha) != sha:  # git takes 40 zeros as "delete the record"
            raise RemoteUnavailable("git_failed")
        if gitsafe.run_mirror(m, "update-ref", name, sha).returncode != 0:
            raise RemoteUnavailable("git_failed")
