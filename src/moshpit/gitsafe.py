"""moshpit's own git calls.

Two layers live here.

The older one, `run`, `pinned` and `branch_sha`, runs git on a project repo or one of its task worktrees on the host. An
agent can change files in its worktree, and a git config or hook there would run a program on the host the next time
moshpit calls git. So these calls name the git dir themselves (GIT_DIR, GIT_COMMON_DIR: taken from the main repo's
registry of worktrees, never from the worktree's own `.git` file or `commondir`) and turn off fsmonitor and hooks.
Their callers are unchanged and so is their behaviour.

The hardened runner, `run_mirror`, `run_remote` and `run_agent`, is the one every host git call moves to. Its rules:
- the env is built from nothing (`fixed_env`), never filtered from the parent's;
- every call carries the fixed `-c` options (`fixed_options`) and the arguments a caller passes are guarded
  (`guard_args`): no option that picks another repo, another config or another program;
- `mirror` and `remote` run on the host and only on the moshpit-owned mirror, which is checked on every call
  (`check_mirror`); `remote` also reaches the network through one pinned ssh (`ssh_command`);
- `agent` is the only mode that touches a repo an agent can write, and it runs inside the project-command sandbox;
- git older than 2.40 is refused.
"""

import os
import re
import shlex
import stat
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path

from moshpit import sandbox
from moshpit.privacy import git_env
from moshpit.safe_read import read_text_safe

NO_PROGRAMS = ["-c", "core.fsmonitor=", "-c", "core.hooksPath=/dev/null"]


# ---------------------------------------------------------------- the older pinned calls


def _locate(repo: Path | str, cwd: Path | str | None = None) -> tuple[Path, Path]:
    """(git dir, common dir) of `cwd` (the main repo `repo` when None, else one of its worktrees), from the main repo's
    registry (`registered_gitdir`, which refuses a symlinked `.git` or registry and compares dirs by identity).
    Raises ValueError for a directory the repo does not list as one of its worktrees."""
    return registered_gitdir(repo, cwd), Path(repo).resolve() / ".git"


def pinned(repo: Path | str, cwd: Path | str | None = None) -> tuple[list[str], dict[str, str]]:
    """(leading git args, env) for a git call in `cwd` (the main repo `repo` when None, else one of its worktrees).
    Raises ValueError for a directory the repo does not list as one of its worktrees."""
    gitdir, common = _locate(repo, cwd)
    env = git_env()
    env.update(GIT_DIR=str(gitdir), GIT_COMMON_DIR=str(common))
    return list(NO_PROGRAMS), env


def registered_gitdir(repo: Path | str, cwd: Path | str | None = None) -> Path:
    """The git dir of `cwd` as the main repo `repo` records it: `<repo>/.git` for the main checkout (`cwd` None or the
    repo), else the `<repo>/.git/worktrees/<id>` whose `gitdir` file points back at `cwd`. Read from the main repo's
    registry, never from the worktree's own `.git` file; the dirs are compared by identity (device and inode), so
    another spelling of a path is no way round. A `.git`, a `worktrees` or a `worktrees/<id>` that is a symlink is never
    accepted: it could lead to another repo's git dir. Raises ValueError for a dir the repo does not list as a
    worktree."""
    repo = Path(repo).resolve()
    common = repo / ".git"
    if common.is_symlink() or not common.is_dir():
        raise ValueError(f"{repo} is not the main checkout of a repo")
    here = repo if cwd is None else Path(cwd).resolve()
    if here == repo:
        return common
    try:
        want = os.stat(here)
    except OSError:
        raise ValueError(f"{here} is not a worktree of {repo}") from None
    registry = common / "worktrees"
    if registry.is_symlink():  # a link could lend the project another repo's list of worktrees
        raise ValueError(f"{here} is not a worktree of {repo}")
    for d in sorted(registry.glob("*")):
        if d.is_symlink():
            continue
        try:
            recorded = read_text_safe(d / "gitdir", max_bytes=4096).strip()
            st = os.stat(Path(recorded).parent)
        except (OSError, ValueError):
            continue
        if (st.st_dev, st.st_ino) == (want.st_dev, want.st_ino):
            return d
    raise ValueError(f"{here} is not a worktree of {repo}")


def branch_sha(repo: Path | str, branch: str) -> str:
    """The commit `refs/heads/<branch>` of the main repo `repo` points at, as a full id, through a pinned call (never
    a git started in an agent's worktree). Raises GateError 409 for a bad name, a missing branch or a non-commit."""
    from moshpit.gates.errors import GateError
    if not branch or branch.startswith("-"):
        raise GateError(409, "GIT_FAILED", f"'{branch[:60]}' is not a branch name")
    r = run(repo, "show-ref", "--verify", "--hash", f"refs/heads/{branch}")
    sha = r.stdout.strip()
    if r.returncode != 0 or not sha:
        raise GateError(409, "GIT_FAILED", f"git show-ref failed: {(r.stderr or r.stdout).strip()}")
    if run(repo, "rev-parse", "--verify", f"{sha}^{{commit}}").stdout.strip() != sha:
        raise GateError(409, "GIT_FAILED", f"'{branch[:60]}' does not point at a commit")
    return sha


def run(repo: Path | str, *args: str, cwd: Path | str | None = None, text: bool = True,
        check: bool = False) -> subprocess.CompletedProcess:
    """`git <args>` in `cwd` (default: the repo), pinned as above. Output is captured."""
    pre, env = pinned(repo, cwd)
    return subprocess.run(["git", "-C", str(cwd or repo), *pre, *args], capture_output=True, text=text, env=env,
                          check=check)


# ---------------------------------------------------------------- the hardened runner

SSH = "/usr/bin/ssh"             # a test seam: only tests set it (a fake ssh)
EXTRA_PROTOCOLS: tuple[str, ...] = ()  # a test seam: only tests set it, to ("file",) for file:// remotes
MIN_GIT = (2, 40)                # GIT_ATTR_SOURCE and merge-tree --write-tree
FIXED_PATH = "/usr/bin:/bin"
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
KNOWN_PROTOCOLS = ("ssh", "file")
MODES = ("mirror", "remote", "agent")

# On every call, before the subcommand. A repo's own config cannot turn any of them back on: -c beats it.
FIXED_C = ("core.fsmonitor=", "core.hooksPath=/dev/null", "gc.auto=0", "maintenance.auto=false", "core.pager=cat",
           "credential.helper=", "core.attributesFile=/dev/null", "protocol.allow=never")

# Long options a caller may never pass. A prefix of one counts too: git accepts an unambiguous abbreviation.
FORBIDDEN_LONG = ("upload-pack", "receive-pack", "exec", "exec-path", "config-env", "git-dir", "work-tree",
                  "namespace", "textconv", "filters", "ext-diff")
DIFF_LIKE = frozenset({"diff", "log", "show", "diff-tree", "diff-index", "diff-files", "format-patch", "whatchanged"})
_SUBCOMMAND = re.compile(r"[a-z][a-z0-9-]*\Z")
_VERSION = re.compile(r"git version (\d+)\.(\d+)")


class RunnerError(Exception):
    """A call the runner refused to make."""


class ArgRefused(RunnerError):
    """A caller passed an argument the runner does not allow."""


class GitTooOld(RunnerError):
    """git is older than MIN_GIT, or its version cannot be read."""


class MirrorRefused(RunnerError):
    """The mirror fails its check: no host call runs on it. `category` is a fixed word (symlink, owner_or_mode,
    commondir, alternates, grafts, shallow, attributes, replace, missing, unreadable): callers use it and never parse
    the message."""

    def __init__(self, message: str, category: str | None = None):
        super().__init__(message)
        self.category = category


class HostKeyNotTrusted(RunnerError):
    """No pinned known_hosts file for this remote: no network call runs."""

    category = "host_key"


class SandboxUnavailable(RunnerError):
    """No sandbox here, so no agent-mode call runs."""


def fixed_env(mode: str, git_dir: Path | str, scratch: Path | str, *, common_dir: Path | str | None = None,
              ssh_command: str | None = None) -> dict[str, str]:
    """The env of a git child, built from nothing. `scratch` is an empty moshpit dir: HOME and TMPDIR. Only `remote`
    gets `ssh_command`, only `agent` gets `common_dir`, and only the host modes get GIT_ATTR_SOURCE (the empty tree:
    no .gitattributes applies)."""
    if mode not in MODES:
        raise ValueError(f"unknown mode: {mode}")
    if (mode == "remote") != (ssh_command is not None):
        raise ValueError("an ssh command goes with remote mode and nothing else")
    env = {"PATH": FIXED_PATH, "LANG": "C.UTF-8", "LC_ALL": "C", "HOME": str(scratch), "TMPDIR": str(scratch),
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
           "GIT_NO_REPLACE_OBJECTS": "1", "GIT_DIR": str(git_dir)}
    if mode == "agent":
        if common_dir is None:
            raise ValueError("agent mode pins the common dir too")
        env["GIT_COMMON_DIR"] = str(common_dir)
    else:
        env["GIT_ATTR_SOURCE"] = EMPTY_TREE
    if ssh_command is not None:
        env["GIT_SSH_COMMAND"] = ssh_command
    return env


def fixed_options(protocols: Sequence[str] = ()) -> list[str]:
    """The leading `-c` options of every call: the fixed ones, then every protocol is denied but the ones named."""
    for p in protocols:
        if p not in KNOWN_PROTOCOLS:
            raise ValueError(f"protocol {p!r} cannot be allowed")
    out: list[str] = []
    for o in (*FIXED_C, *(f"protocol.{p}.allow=always" for p in protocols)):
        out.extend(["-c", o])
    return out


def guard_args(args: Sequence[str]) -> None:
    """Refuse what a caller may not pass: it must start with a plain subcommand and no argument may name another repo,
    config or program (`-c`, `-C`, `--upload-pack`, `--exec`, `--config-env`, `--git-dir`, `--work-tree`,
    `--namespace`, `--textconv`, `--filters`, `--ext-diff`, or an abbreviation of a long one). `hash-object` must say
    `--no-filters`. Raises ArgRefused."""
    if not args or not isinstance(args[0], str) or not _SUBCOMMAND.match(args[0]):
        raise ArgRefused("the first argument must be a git subcommand")
    for a in args:
        if not isinstance(a, str) or "\0" in a:
            raise ArgRefused("an argument is not a plain string")
    for a in args[1:]:
        if a == "--":
            raise ArgRefused("pass paths as `paths`, not after a `--`")
        if a.startswith("--"):
            name = a[2:].split("=", 1)[0]
            if any(f.startswith(name) for f in FORBIDDEN_LONG):
                raise ArgRefused(f"{a.split('=', 1)[0]} is not allowed")
        elif a.startswith(("-c", "-C")):
            raise ArgRefused(f"{a[:2]} is not allowed")
    if args[0] == "hash-object" and "--no-filters" not in args:
        raise ArgRefused("hash-object runs only with --no-filters")


def _check_names(kind: str, names: Sequence[str]) -> None:
    for n in names:
        if not isinstance(n, str) or n.startswith("-") or "\0" in n or not n:
            raise ArgRefused(f"a {kind} may not be empty or start with '-'")


def _build(prog: str, args: Sequence[str], refs: Sequence[str], paths: Sequence[str],
           protocols: Sequence[str]) -> list[str]:
    guard_args(args)
    _check_names("ref", refs)
    _check_names("path", paths)
    sub, rest = args[0], list(args[1:])
    if sub in DIFF_LIKE:
        rest = ["--no-textconv", "--no-ext-diff", *rest]
    argv = [prog, *fixed_options(protocols), sub, *rest, *refs]
    if paths:
        argv += ["--", *paths]
    return argv


def ssh_command(key: Path | str, known_hosts: Path | str) -> str:
    """The value of GIT_SSH_COMMAND: ssh without a config file, with the deploy key only, no agent, no prompt, and the
    host key checked against one pinned known_hosts file. moshpit never reads the key."""
    words = [SSH, "-F", "/dev/null", "-i", str(key), "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
             "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={known_hosts}"]
    return " ".join(shlex.quote(w) for w in words)


def _git_version_text() -> str:
    r = subprocess.run(["git", "--version"], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=20,
                       env={"PATH": FIXED_PATH, "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
                            "GIT_CONFIG_GLOBAL": "/dev/null"})
    return r.stdout


def check_git_version(text: str) -> tuple[int, int]:
    """(major, minor) from the output of `git --version`. Raises GitTooOld below MIN_GIT or when unreadable."""
    m = _VERSION.search(text or "")
    want = ".".join(map(str, MIN_GIT))
    if not m:
        raise GitTooOld(f"cannot read the git version; moshpit needs git {want} or newer")
    v = (int(m.group(1)), int(m.group(2)))
    if v < MIN_GIT:
        raise GitTooOld(f"git {v[0]}.{v[1]} is too old; moshpit needs git {want} or newer")
    return v


_version_ok: bool | None = None


def require_git() -> None:
    """Check once per process that the host git is new enough. Raises GitTooOld."""
    global _version_ok
    if _version_ok:
        return
    check_git_version(_git_version_text())
    _version_ok = True


_FORBIDDEN_IN_MIRROR = {"commondir": "commondir", "objects/info/alternates": "alternates", "info/grafts": "grafts",
                        "shallow": "shallow", "info/attributes": "attributes"}


def _own_private_dir(p: Path, what: str) -> None:
    st = os.lstat(p)
    if not stat.S_ISDIR(st.st_mode):
        raise MirrorRefused(f"{what} is not a directory", "unreadable")
    if st.st_uid != os.getuid():
        raise MirrorRefused(f"{what} has the wrong owner", "owner_or_mode")
    if stat.S_IMODE(st.st_mode) != 0o700:
        raise MirrorRefused(f"{what} has the wrong mode (0700 is required)", "owner_or_mode")


def check_mirror(mirror: Path | str) -> Path:
    """The mirror path, when it passes: every part of the path is a real dir (no symlink), the mirror and its parent
    are owned by this user and 0700, and it has no commondir, alternates, grafts, shallow file, info/attributes or
    replace ref. Raises MirrorRefused. (Its config hash is the mirror module's own check.)"""
    p = Path(mirror)
    if not p.is_absolute():
        raise MirrorRefused("the mirror path is not absolute", "unreadable")
    cur = Path(p.anchor)
    for part in p.parts[1:]:
        cur = cur / part
        try:
            if stat.S_ISLNK(os.lstat(cur).st_mode):
                raise MirrorRefused("the mirror path goes through a symlink", "symlink")
        except FileNotFoundError:
            raise MirrorRefused("the mirror does not exist", "missing") from None
        except OSError as e:
            raise MirrorRefused(f"the mirror cannot be read: {e.strerror}", "unreadable") from None
    try:
        _own_private_dir(p.parent, "the mirrors dir")
        _own_private_dir(p, "the mirror")
        for rel, category in _FORBIDDEN_IN_MIRROR.items():
            if os.path.lexists(p / rel):
                raise MirrorRefused(f"the mirror has {rel}", category)
        replace = p / "refs" / "replace"
        if os.path.lexists(replace):
            if not replace.is_dir() or replace.is_symlink():
                raise MirrorRefused("the mirror has refs/replace", "replace")
            for entry in os.scandir(replace):
                raise MirrorRefused(f"the mirror has refs/replace/{entry.name}", "replace")
    except OSError as e:
        raise MirrorRefused(f"the mirror cannot be read: {e.strerror}", "unreadable") from None
    return p


_scratch: Path | None = None


def default_scratch() -> Path:
    """An empty private dir for HOME and TMPDIR of git children, made once per process."""
    global _scratch
    if _scratch is None or not _scratch.is_dir():
        _scratch = Path(tempfile.mkdtemp(prefix="moshpit-git-"))
    return _scratch


def _spawn(argv: list[str], env: dict[str, str], cwd: Path, input: str | bytes | None, text: bool,
           timeout: float | None) -> subprocess.CompletedProcess:
    kw: dict = {"input": input} if input is not None else {"stdin": subprocess.DEVNULL}
    return subprocess.run(argv, env=env, cwd=str(cwd), capture_output=True, text=text, timeout=timeout, **kw)


def run_mirror(mirror: Path | str, *args: str, refs: Sequence[str] = (), paths: Sequence[str] = (),
               scratch: Path | str | None = None, input: str | bytes | None = None, text: bool = True,
               timeout: float | None = 120, protocols: Sequence[str] = ()) -> subprocess.CompletedProcess:
    """`git <args> <refs> -- <paths>` on the moshpit mirror, on the host, with the fixed env and options. `protocols`
    may name "file" (the import by sha). Raises ArgRefused, GitTooOld or MirrorRefused before anything starts."""
    argv = _build("git", args, refs, paths, protocols)
    require_git()
    m = check_mirror(mirror)
    sc = Path(scratch) if scratch else default_scratch()
    return _spawn(argv, fixed_env("mirror", m, sc), sc, input, text, timeout)


def run_remote(mirror: Path | str, *args: str, key: Path | str, known_hosts: Path | str,
               refs: Sequence[str] = (), paths: Sequence[str] = (), scratch: Path | str | None = None,
               input: str | bytes | None = None, text: bool = True,
               timeout: float | None = 300) -> subprocess.CompletedProcess:
    """Like `run_mirror`, plus the network over the one pinned ssh (and the test seam's protocols). `known_hosts` must
    be a regular 0600 file that a human wrote; without it no call runs. Raises HostKeyNotTrusted."""
    argv = _build("git", args, refs, paths, ("ssh", *EXTRA_PROTOCOLS))
    require_git()
    m = check_mirror(mirror)
    kh = Path(known_hosts)
    try:
        st = os.lstat(kh)
    except OSError:
        raise HostKeyNotTrusted("the forge host key is not trusted") from None
    if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600 or st.st_uid != os.getuid():
        raise HostKeyNotTrusted("the known_hosts file is not a private regular file")
    sc = Path(scratch) if scratch else default_scratch()
    return _spawn(argv, fixed_env("remote", m, sc, ssh_command=ssh_command(key, kh)), sc, input, text, timeout)


def run_agent(repo: Path | str, *args: str, refs: Sequence[str] = (), paths: Sequence[str] = (),
              cwd: Path | str | None = None, data_dir: Path | str | None = None, timeout: float = 120,
              protocols: Sequence[str] = (), ro: Sequence[Path | str] = (),
              rw: Sequence[Path | str] = ()) -> subprocess.CompletedProcess:
    """`git <args>` on the agent repo `repo` (or one of its worktrees, `cwd`), inside the project-command sandbox:
    no network, no secrets, only the project's own paths. The git dir comes from the main repo's registry. Git runs
    under `env -i` with the fixed env, so what the sandbox sets is not what git sees. Writes need the git dir in `rw`.
    Raises ArgRefused, GitTooOld, SandboxUnavailable, ValueError (a cwd that is no worktree of `repo`)."""
    argv = _build("/usr/bin/git", args, refs, paths, protocols)
    require_git()
    gitdir, common = _locate(repo, cwd)
    here = Path(repo if cwd is None else cwd).resolve()
    env = fixed_env("agent", gitdir, "/tmp", common_dir=common)
    cmd = ["/usr/bin/env", "-i", *(f"{k}={v}" for k, v in env.items()), *argv]
    r = sandbox.run_project_command(cmd, kind="git", cwd=here, timeout=timeout, data_dir=data_dir, network="none",
                                    ro=ro, rw=rw, repo=Path(repo).resolve())  # a worktree's `.git` must be the one `repo` records
    if r.limit == "unavailable":
        raise SandboxUnavailable(r.reason)
    if r.limit or r.returncode is None:
        raise RunnerError(f"git hit the {r.limit or 'unknown'} limit")
    return subprocess.CompletedProcess(cmd, r.returncode, r.stdout, r.stderr)
