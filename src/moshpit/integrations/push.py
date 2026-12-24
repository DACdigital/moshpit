"""Guarded git push after a successful merge. A push problem never undoes the merge.

Guards: the `origin` URL must equal the configured remote, the branch must be on the allow list, and the
argv never has a force flag or a "+" refspec. moshpit never reads the ssh key; it only gives its path to ssh.

The boundary is the gate (`mirror_source`): no push runs unless its source is a moshpit-owned mirror that agents cannot
write. Everything else here checks a repo an agent can write, so it is defence in depth, not the boundary."""

import hashlib
import logging
import os
import re
import sqlite3
import stat
import subprocess
from pathlib import Path
from typing import NamedTuple

from moshpit import audit, db, gitsafe, mirror_remote
from moshpit.flow.gitio import REPO_LOCK
from moshpit.integrations import config
from moshpit.privacy import git_env, scrub_paths

TIMEOUT_S = 120


class PushRefused(Exception):
    pass


NEEDS_MIRROR = "push needs the moshpit mirror"
PUSH_NOTE = "pushing is off until the moshpit mirror lands"


def mirror_source(project: dict) -> Path | None:
    """The repo a push may run from: a moshpit-owned mirror of the project that agents cannot write, or None.
    Today there is none, so every push is refused (NEEDS_MIRROR). A later item provides the mirror and returns its
    path here. The repo in `project["repo_path"]` is never a source: an agent writes its `.git`, and pinning git to a
    `.git` the agent can write cannot be made safe."""
    return None


def build_argv(branch: str, remote: str = "origin", src: str | None = None) -> list[str]:
    """The one place that builds the push command (after `git -C <repo> -c core.hooksPath=/dev/null`).
    `src` is the commit to push (default: the branch itself); `remote` is the URL or name."""
    ref = f"refs/heads/{branch}"
    argv = ["-c", "push.pushOption=", "-c", "push.gpgSign=false", "push", "--no-follow-tags",
            "--recurse-submodules=no", remote, f"{src or ref}:{ref}"]
    for a in argv:
        if a in ("-f", "--force") or a.startswith("--force") or a.startswith("+") or ":+" in a:
            raise PushRefused(f"forbidden push argument: {a}")
    return argv


def branch_allowed(entries, branch: str) -> bool:
    """The one allow-list check. An entry is an exact branch name, or a pattern ending in "/*" that matches
    one more path segment (`task/*` matches `task/T-1`, not `task/a/b`). Any other wildcard is a ConfigError."""
    if not isinstance(entries, (list, tuple)):
        raise config.ConfigError("push.branches must be a list of branch names")
    allowed = False
    if any(c in "*?[:~^ \\" or ord(c) < 32 or ord(c) == 127 for c in branch):
        for e in entries:  # a bad entry is still a config error
            branch_allowed([e], "x")
        return False
    for e in entries:
        if not isinstance(e, str) or not e or e.startswith("/") or any(c in e[:-2 if e.endswith("/*") else None] for c in "*?["):
            raise config.ConfigError(f"push.branches entry {e!r}: use an exact branch name or a pattern ending in '/*'")
        if e.endswith("/*"):
            rest = branch[len(e) - 1:] if branch.startswith(e[:-1]) else ""
            allowed = allowed or bool(rest) and "/" not in rest
        else:
            allowed = allowed or e == branch
    return allowed


GIT_DIR_MISMATCH = "git does not resolve the repo to its own git directory"

# Variables that tell git where a repo, its objects or its work tree are. None may come from the caller's env.
_GIT_LOCATION_VARS = ("GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM",
                      "GIT_WORK_TREE", "GIT_CEILING_DIRECTORIES", "GIT_INDEX_FILE", "GIT_NAMESPACE")
# Variables that move git's config, protocol rules, programs, history or output. GIT_CONFIG is the exact name (the
# GIT_CONFIG_* ones are set on purpose and kept); every name that starts with GIT_TRACE goes too.
_GIT_OTHER_VARS = ("GIT_CONFIG", "GIT_ALLOW_PROTOCOL", "GIT_EXEC_PATH", "GIT_SHALLOW_FILE", "GIT_GRAFT_FILE")


def _dropped_var(name: str) -> bool:
    return name in _GIT_LOCATION_VARS or name in _GIT_OTHER_VARS or name.startswith("GIT_TRACE")


def _pinned_git_dir(repo) -> str | None:
    """The one git dir moshpit trusts for `repo`: `<repo>/.git`, only if it is, by lstat, a real directory (not a
    symlink, not a `gitdir:` file) with no `commondir` file and no `objects/info/alternates` file. A linked worktree is
    not a project repo, so it has none. None if the repo is not in that shape.

    This is a check, not a boundary. Git 2.43's files ref backend reads `$GIT_DIR/commondir` even when GIT_COMMON_DIR
    is set, so only this lstat check stops a commondir, and an agent can write one between the check and the git call
    (a race). An agent can also point loose refs, `objects` or its fan-out dirs at another repo with no file this
    function can see. The boundary is `mirror_source`."""
    dot_git = os.path.join(repo, ".git")
    try:
        if (not stat.S_ISDIR(os.lstat(dot_git).st_mode) or os.path.lexists(os.path.join(dot_git, "commondir"))
                or os.path.lexists(os.path.join(dot_git, "objects", "info", "alternates"))):
            return None
    except OSError:
        return None
    return os.path.realpath(dot_git)


def _git(repo, *args, env=None, protocols: tuple[str, ...] = ()):
    """One git call in `repo`, with GIT_DIR and GIT_COMMON_DIR pinned to the repo's own `.git` (see _pinned_git_dir),
    so git does not discover a repo or follow a .git file or symlink. The pin does not stop git from reading a
    commondir (git 2.43 does, whatever GIT_COMMON_DIR says): `_pinned_git_dir` refuses one on every call, and a
    commondir written after that check is a race it cannot close. No pin: PushRefused.
    `protocols` is what this call may use for the network (none: no network). It replaces what `env` says."""
    git_dir = _pinned_git_dir(repo)
    if git_dir is None:
        raise PushRefused(GIT_DIR_MISMATCH)
    base = {k: v for k, v in (git_env() if env is None else env).items() if not _dropped_var(k)}
    base["GIT_DIR"] = base["GIT_COMMON_DIR"] = git_dir
    base["GIT_ALLOW_PROTOCOL"] = ":".join(protocols)  # it beats every protocol.* key of the config
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=base,
                          timeout=TIMEOUT_S)


# Protocols git may use besides ssh. Empty in production; tests that push to a local bare repo set ("file",).
EXTRA_PROTOCOLS: tuple[str, ...] = ()


def _net_protocols() -> tuple[str, ...]:
    """What GIT_ALLOW_PROTOCOL of a network call names: the same protocols as its `-c` options."""
    return ("ssh", *EXTRA_PROTOCOLS)


def _net_opts(extra: tuple[str, ...] | None = None) -> list[str]:
    """The `git -c` options of every network call: no hooks, and only ssh (so ext::, file and the rest are off,
    whatever the repo config says: a -c option beats it)."""
    extra = EXTRA_PROTOCOLS if extra is None else extra
    opts = ["-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0", "-c", "protocol.allow=never",
            "-c", "protocol.ssh.allow=always"]
    for proto in extra:
        opts += ["-c", f"protocol.{proto}.allow=always"]
    return opts


# What a normal repo has in its own config. Anything else is refused: a repo config can route a push elsewhere or
# run code. The keys below are only present, never used: the push goes to the configured URL with an explicit
# refspec, so another remote's url or fetch, a submodule's url or path, and the sparse-checkout, lfs and pull keys
# change nothing. A remote name other than origin must be a plain word, so a name like a URL (which the task push
# would treat as that remote) or `origin.url=x` is refused. No gc.* or maintenance.* key (gc.recentObjectsHook
# runs a command), no uploadpack, receivepack, pushurl, proxy or submodule.*.update. No core.worktree, with any
# value: it points git at another directory as the work tree. The push needs no work tree, moshpit never sets it.
_ALLOWED_KEYS = re.compile(
    r"core\.(repositoryformatversion|filemode|bare|logallrefupdates|ignorecase|precomposeunicode|autocrlf|eol"
    r"|symlinks|sparsecheckout|sparsecheckoutcone|sharedrepository)"
    r"|extensions\.(worktreeconfig|refstorage)"
    r"|remote\.origin\.(url|fetch|promisor|partialclonefilter)"
    r"|remote\.[A-Za-z0-9_-]+\.(url|fetch)"
    r"|submodule\.active"
    r"|submodule\.[A-Za-z0-9_./-]+\.(url|path|active)"
    r"|lfs\.repositoryformatversion"
    r"|pull\.rebase"
    r"|branch\..+\.(remote|merge|rebase)"
    r"|user\.(name|email)")


# The only section names a refusal may print. Any other section (it can be a secret) is "other".
_SECTIONS = frozenset({"core", "remote", "url", "http", "credential", "include", "includeif", "submodule", "push",
                       "protocol", "gc", "maintenance", "alias", "gpg", "transfer", "ssh", "branch", "user",
                       "extensions"})


def _key_label(key: str) -> str:
    """What a refusal says about a key: a category from a closed set and a short hash, never the key (a section or a
    subsection can hold a credential, for example url.https://user:token@host/.insteadOf). The hash tells two
    refusals apart."""
    section = key.partition(".")[0].lower()
    return f"{section if section in _SECTIONS else 'other'}.* key, id {hashlib.sha256(key.encode()).hexdigest()[:8]}"


# Git prints the value of a typed key that has a bad value ("bad boolean config value 'X' for 'core.ignorecase'"),
# and that text must never reach an audit row or a bus event. So each typed key is allowed only with a value that git
# itself reads. Which comparison git uses differs per key (checked in git's source, config.c, setup.c, environment.c,
# rebase.c, refs.c, list-objects-filter-options.c), and so does ours:
#   - bool: git's own parser. We ask git (`git config --type=bool`), so we never copy its rules. It reads the words
#     true/false/yes/no/on/off without regard to case, and any integer. A key with no `=` is true; "" is false.
#   - folded: a word git compares with strcasecmp, so we lower-case before the comparison.
#   - exact: a word git compares with strcmp, so we compare it as written ("UMASK" and "Group" are not words).
#   - shape: a regex, matched as written (git matches the prefixes and type names with strcmp).
class _Typed(NamedTuple):
    bool_ok: bool = False  # a value git's bool parser reads is allowed (and so is a key with no value)
    exact: frozenset[str] = frozenset()
    folded: frozenset[str] = frozenset()
    shape: re.Pattern[str] | None = None


_TYPED_SPEC: list[tuple[str, _Typed]] = [
    # git_config_bool for all of these.
    (r"core\.(filemode|bare|ignorecase|precomposeunicode|symlinks|sparsecheckout|sparsecheckoutcone)", _Typed(True)),
    (r"extensions\.worktreeconfig|remote\.origin\.promisor|submodule\.[A-Za-z0-9_./-]+\.active", _Typed(True)),
    # strcasecmp(value, "input"), else git_config_bool.
    (r"core\.autocrlf", _Typed(True, folded=frozenset({"input"}))),
    # strcasecmp(value, "always"), else git_config_bool.
    (r"core\.logallrefupdates", _Typed(True, folded=frozenset({"always"}))),
    # strcasecmp with lf, crlf and native; any other value is ignored by git, we refuse it.
    (r"core\.eol", _Typed(folded=frozenset({"lf", "crlf", "native"}))),
    # git_config_perm, not the bool parser: strcmp with umask, group, all, world, everybody; then an octal number
    # (strtol, so 07777, 777 and -1 are read as modes: world-writable refs, or git dies and prints the value);
    # then git_config_bool. A bool probe would allow all of those, so this key never uses it. Only the values that
    # keep git's default mode are allowed: false and 0 (umask) and the word umask. A key with no value is group.
    (r"core\.sharedrepository", _Typed(exact=frozenset({"false", "umask", "0"}))),
    # rebase_parse_value: git_parse_maybe_bool, then strcmp with merges, m, interactive, i.
    (r"pull\.rebase|branch\..+\.rebase", _Typed(True, exact=frozenset({"merges", "m", "interactive", "i"}))),
    # strcmp with the backend names (git also takes a URI form; we do not).
    (r"extensions\.refstorage", _Typed(exact=frozenset({"files", "reftable"}))),
    # A defence for a future git: git refuses a bad value (it dies on a version it does not know) before this check.
    (r"core\.repositoryformatversion", _Typed(exact=frozenset({"0", "1"}))),
    # Read by git-lfs, not by git, and never run here: the one value it writes.
    (r"lfs\.repositoryformatversion", _Typed(exact=frozenset({"0"}))),
    # The filter-spec parser: strcmp with blob:none, skip_prefix for blob:limit=, tree:, object:type=. Git also takes
    # a size suffix in capitals (1M) and other filters (sparse:, combine:); we refuse those.
    (r"remote\.origin\.partialclonefilter",
     _Typed(shape=re.compile(r"blob:none|blob:limit=[0-9]+[kmg]?|tree:[0-9]+|object:type=(tag|commit|tree|blob)"))),
]
_TYPED_VALUES = [(re.compile(p), typed) for p, typed in _TYPED_SPEC]


def _git_reads_bool(repo, env, key: str, value: str) -> bool:
    """True if git's own bool parser reads `value`. The value goes in as command-line config (`-c`), so it beats the
    repo's. Git's output, which has the value on failure, is dropped: only the exit code is used. A key with an
    `=` cannot be given to `-c`, so it is not read (refused)."""
    if "=" in key:
        return False
    return _git(repo, "-c", f"{key}={value}", "config", "--type=bool", "--get", key, env=env).returncode == 0


def _value_ok(repo, env, key: str, value: str | None) -> bool:
    """True if `key` is untyped, or `value` is one git reads (see above). `value` is None for a key with no `=`."""
    for pattern, typed in _TYPED_VALUES:
        if not pattern.fullmatch(key):
            continue
        if value is None:
            return typed.bool_ok  # a key with no value is true, for the keys that take a boolean
        if value in typed.exact or value.lower() in typed.folded:
            return True
        if typed.shape is not None and typed.shape.fullmatch(value):
            return True
        # A key set twice, once with a non-bool word, is listed twice and the bad entry is refused (fails closed).
        return typed.bool_ok and _git_reads_bool(repo, env, key, value)
    return True


log = logging.getLogger(__name__)


def _failure(what: str, r: subprocess.CompletedProcess) -> str:
    """What a failed git call may say: a fixed category, the exit code and a short hash of the output (so two
    failures can be told apart). The raw output goes only to the server log at debug level, never to an audit row,
    a reason, an outcome or a bus event: git can print a config value, a URL or a token."""
    out = f"{r.stderr or ''}{r.stdout or ''}"
    log.debug("%s: exit %s: %s", what, r.returncode, scrub_paths(out.strip()[-500:]))
    return f"{what} (exit {r.returncode}, id {hashlib.sha256(out.encode(errors='replace')).hexdigest()[:8]})"


def _exc_text(e: Exception) -> str:
    """An exception for a report: its type, and its message only for a ConfigError (moshpit's own text). Others,
    like a timeout, carry the command line, which has the remote URL."""
    return f"{type(e).__name__}: {e}" if isinstance(e, config.ConfigError) else type(e).__name__


def _config_problem(repo, env) -> str | None:
    """Refuse unless every key of the repo's effective local config (includes and worktree config too) is on the
    allow list. The reason has a category and an id, never the key text or a value. System and global config are
    off through `env`. The listing is NUL-separated (scope, origin, then `key\nvalue`), so a value or a subsection
    cannot pass for another key."""
    r = _git(repo, "config", "--list", "-z", "--show-origin", "--show-scope", env=env)
    if r.returncode != 0:
        return "the repo config cannot be read"
    fields = r.stdout.split("\0")
    if fields and fields[-1] == "":
        fields.pop()
    if not fields or len(fields) % 3:  # a real repo always lists core.repositoryformatversion; git 2.45+ lists
        return "the repo config cannot be read"  # nothing for a v0 repo with extensions.refstorage (it ignores it)
    for key_value in fields[2::3]:
        key, has_value, value = key_value.partition("\n")
        if not _ALLOWED_KEYS.fullmatch(key) or not _value_ok(repo, env, key, value if has_value else None):
            return f"the repo config has a key or value that is not allowed ({_key_label(key)})"
    return None


def _url_problem(repo, remote, env=None) -> str | None:
    url = _git(repo, "remote", "get-url", "--push", "--all", "origin", env=env)
    urls = [u.strip() for u in url.stdout.splitlines() if u.strip()] if url.returncode == 0 else []
    if not urls or any(u != remote for u in urls):
        return "origin does not push to the configured remote"  # no URL: it may carry a token
    return None


def _repo_problem(repo, remote, env) -> str | None:
    """The check before any network call, the same for the main push, the branch delete and the task push."""
    if _pinned_git_dir(repo) is None:  # category only, never a path; every _git call below is then pinned
        return GIT_DIR_MISMATCH
    bad = _config_problem(repo, env) or _url_problem(repo, remote, env)
    if bad:
        return bad
    if _git(repo, "config", "--get-regexp", r"^url\..*\.(insteadof|pushinsteadof)$", env=env).returncode == 0:
        return "the repo config rewrites remote URLs (url.*.insteadOf)"
    return None


HOST_NOT_CONFIRMED = ("the forge host key is not confirmed: a person must compare its fingerprint with the one the "
                      "forge publishes and confirm it; moshpit never trusts a host by itself")


def _env(cfg, data_dir=None, pid: str = "") -> dict:
    """The non-interactive env: git never prompts. Without `data_dir` it is for local git and ssh cannot run. With it,
    for a call that reaches the network, ssh is gitsafe's one command, with the configured key and the project's
    confirmed host key file; raises PushRefused (a plain reason, no path) before any network call."""
    # No identity or GIT_CONFIG_* variables, and no forge or product tokens: git and ssh never need them.
    base = {k: v for k, v in git_env().items()
            if not k.startswith(("MOSHPIT_FORGE_", "MOSHPIT_PRODUCT_")) and not _dropped_var(k)}
    base.update(gitsafe.no_ssh_env(), GIT_TERMINAL_PROMPT="0",
                GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null")  # only the repo config is read, and vetted
    if data_dir is None:
        return base
    try:
        key = Path(str(cfg["key"])).expanduser()
    except (RuntimeError, ValueError):  # a user that does not exist, or a NUL byte after `~`
        raise PushRefused(gitsafe.KeyFileRefused.TEXT) from None
    try:
        hosts = mirror_remote.known_hosts_file(data_dir, pid)
        gitsafe.check_key_file(key)
        gitsafe.check_known_hosts(hosts)
        return {**base, **gitsafe.ssh_env(key, hosts)}
    except (gitsafe.HostKeyNotTrusted, mirror_remote.RemoteUnavailable):
        raise PushRefused(HOST_NOT_CONFIRMED) from None
    except gitsafe.KeyFileRefused:
        raise PushRefused(gitsafe.KeyFileRefused.TEXT) from None
    except gitsafe.SshPathRefused:
        raise PushRefused(gitsafe.SshPathRefused.TEXT) from None


def push_after_merge(conn: sqlite3.Connection, bus, project: dict, merge_commit: str, *, actor_type: str,
                     actor_id: str) -> dict:
    """Push the project's main branch if integrations.yaml allows it. Never raises. Returns {outcome, ...}."""
    pid, repo, branch = project["id"], project["repo_path"], project["main_branch"]
    try:
        cfg = config.section(config.data_dir_of(conn), pid, "push")
        if not cfg:
            return {"outcome": "off"}
        if mirror_source(project) is None:  # the gate: before any git call; the merge itself is done
            return _report(conn, bus, pid, "push refused",
                           {"remote": str(cfg.get("remote") or ""), "ref": f"refs/heads/{branch}", "reason": NEEDS_MIRROR},
                           actor_type, actor_id)
        return _push(conn, bus, pid, repo, branch, merge_commit, cfg, actor_type, actor_id)
    except Exception as e:  # the merge is done; report, do not raise
        return _report(conn, bus, pid, "push failed", {"error": _exc_text(e), "ref": branch},
                       actor_type, actor_id)


def _report(conn, bus, pid, action, detail, actor_type, actor_id) -> dict:
    """The human notice: an audit entry plus a bus event of kind "push" (the UI shows it)."""
    audit.record(conn, pid, action, "push", detail.get("ref", "-"), detail, actor_type=actor_type, actor_id=actor_id)
    conn.commit()
    outcome = {"pushed": "pushed", "push refused": "refused", "push failed": "failed"}[action]
    if bus:
        bus.publish({"project_id": pid, "run_id": None, "kind": "push", "outcome": outcome, **detail})
    return {"outcome": outcome, **detail}


def _push(conn, bus, pid, repo, branch, merge_commit, cfg, actor_type, actor_id) -> dict:
    remote = str(cfg.get("remote") or "")
    ref = f"refs/heads/{branch}"
    base = {"remote": remote, "ref": ref}

    def refuse(reason):
        return _report(conn, bus, pid, "push refused", {**base, "reason": reason}, actor_type, actor_id)

    allowed = cfg.get("branches") or []
    if not remote or not cfg.get("key"):
        return refuse("push config needs remote and key")
    if not branch_allowed(allowed, branch):
        return refuse(f"branch '{branch}' is not in the allow list")
    try:
        env = _env(cfg, config.data_dir_of(conn), pid)
    except PushRefused as e:
        return refuse(str(e))
    # The repo config is not trusted: only known keys, and every push URL must be the configured remote.
    bad = _repo_problem(repo, remote, env)
    if bad:
        return refuse(bad)
    try:
        argv = build_argv(branch, "origin", merge_commit)  # the merge commit, not whatever the branch is now
    except PushRefused as e:
        return refuse(str(e))
    old = _git(repo, "rev-parse", "--verify", f"refs/remotes/origin/{branch}", env=env)
    old_sha = old.stdout.strip() if old.returncode == 0 else "none"
    # Repo hooks never run here: this process is not sandboxed and its env names the deploy key.
    r = _git(repo, *_net_opts(), *argv, env=env, protocols=_net_protocols())
    detail = {**base, "old": old_sha, "new": merge_commit, "range": f"{old_sha[:8]}..{merge_commit[:8]}"}
    if r.returncode != 0:
        # No retry, no force: a rejected push (for example not a fast-forward) waits for a human.
        return _report(conn, bus, pid, "push failed", {**detail, "output": _failure("push failed", r)},
                       actor_type, actor_id)
    return _report(conn, bus, pid, "pushed", detail, actor_type, actor_id)


def delete_remote_branch(conn: sqlite3.Connection, project: dict, branch: str, *, actor_type: str,
                         actor_id: str) -> dict:
    """Delete a merged task branch on the remote, through the same guards as the push. Never raises.
    Returns {outcome: "deleted" | "absent" | "failed" | "refused" | "off", ...}. A missing remote branch is not an error."""
    pid, repo = project["id"], project["repo_path"]
    detail = {"branch": branch}
    try:
        cfg = config.section(config.data_dir_of(conn), pid, "push")
        if not cfg:
            return {"outcome": "off"}
        remote = str(cfg.get("remote") or "")
        detail["remote"] = remote
        problem = None
        if not remote or not cfg.get("key"):
            problem = "push config needs remote and key"
        elif mirror_source(project) is None:  # the gate: before any git call
            problem = NEEDS_MIRROR
        elif (not branch.startswith("task/") or branch == project["main_branch"]
              or branch in [e for e in (cfg.get("branches") or []) if not str(e).endswith("/*")]):
            problem = f"'{branch}' is a protected branch"
        else:
            try:
                env = _env(cfg, config.data_dir_of(conn), pid)
                problem = _repo_problem(repo, remote, env)
            except PushRefused as e:
                problem = str(e)
        if problem:
            outcome, action, detail = "refused", "remote branch delete refused", {**detail, "reason": problem}
        else:
            r = _git(repo, *_net_opts(), "push", "origin", "--delete", f"refs/heads/{branch}",
                     env={**env, "LC_ALL": "C"},  # LC_ALL: the "does not exist" check reads English
                     protocols=_net_protocols())
            err = (r.stderr or r.stdout).strip()
            if r.returncode == 0:
                outcome, action = "deleted", "remote branch deleted"
            elif "remote ref does not exist" in err:
                outcome, action = "absent", "remote branch already gone"
            else:
                outcome, action, detail = ("failed", "remote branch delete failed",
                                          {**detail, "output": _failure("delete failed", r)})
    except Exception as e:  # incl. the timeout; the merge is done
        outcome, action, detail = "failed", "remote branch delete failed", {**detail, "error": _exc_text(e)}
    audit.record(conn, pid, action, "branch", branch, detail, actor_type=actor_type, actor_id=actor_id)
    conn.commit()
    return {"outcome": outcome, **detail}


_TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_NOT_FF = "not a fast-forward of the remote branch; moshpit never forces a push"


def _valid_task_id(task_id: str) -> bool:
    return (isinstance(task_id, str) and _TASK_ID.fullmatch(task_id) is not None and ".." not in task_id
            and not task_id.endswith((".", ".lock")))


def _task_push(project: dict, cfg: dict | None, branch: str, data_dir) -> tuple[str, str]:
    """The guarded push of one task branch, no database. Returns (outcome, reason).

    The repo's own .git/config is not trusted (an agent can write it): the push goes to the configured URL
    given on the command line (so remote.<name>.* is not read), with an explicit `<sha>:refs/heads/<branch>`
    refspec and flags that switch off tags, submodules and push options. A url.*.insteadOf rewrite is refused.

    REPO_LOCK covers the local checks and the read of the commit, never a network call: every writer that commits
    waits for that lock, most of them with the database write lock held."""
    repo = project["repo_path"]
    remote = str(cfg.get("remote") or "") if cfg else ""
    if not cfg or not remote or not cfg.get("key"):
        return "refused", "push config needs remote and key"
    if mirror_source(project) is None:  # the gate: before any git call
        return "refused", NEEDS_MIRROR
    try:
        allowed = branch_allowed(cfg.get("branches") or [], branch)
    except config.ConfigError as e:
        return "refused", f"push.branches is invalid: {e}"
    if not allowed:
        return "skipped", "branch not allowed"
    try:
        env = {**_env(cfg, data_dir, project["id"]), "LC_ALL": "C"}  # LC_ALL: the refusal check reads English
    except PushRefused as e:
        return "refused", str(e)
    ref = f"refs/heads/{branch}"
    with REPO_LOCK:  # local git only
        bad = _repo_problem(repo, remote, env)
        if bad:
            return "refused", bad
        local = _git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}", env=env)
    if local.returncode != 0:
        return "failed", f"local branch '{branch}' not found"
    sha = local.stdout.strip()
    # Whether the forge has the commit is asked of the forge; a tracking ref may be stale.
    ls = _git(repo, *_net_opts(), "ls-remote", remote, ref, env=env, protocols=_net_protocols())
    if ls.returncode != 0:
        return "failed", _failure("ls-remote failed", ls)
    for line in ls.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == ref and parts[0] == sha:
            return "skipped", "no new commits"
    argv = build_argv(branch, remote, sha)
    r = _git(repo, *_net_opts(), *argv, env=env, protocols=_net_protocols())
    if r.returncode == 0:
        return "ok", ""
    err = (r.stderr or r.stdout).strip()
    if "non-fast-forward" in err or "fetch first" in err or "[rejected]" in err:
        return "refused", _NOT_FF
    return "failed", _failure("push failed", r)


def push_task_branch(conn: sqlite3.Connection, project: dict, task_id: str) -> dict:
    """Push local `task/<task_id>` with the guards of the main push, fast-forward only. Never raises.
    Writes one `forge push` audit row. Returns {ok, outcome, reason}; outcome is ok, skipped, failed or refused.
    If the caller has a transaction open, nothing is pushed and nothing is written: outcome failed."""
    if conn.in_transaction:  # the audit write needs the lock; a rollback would drop the caller's work
        return {"ok": False, "outcome": "failed", "reason": "a database transaction is open; nothing was pushed"}
    branch = f"task/{task_id}"
    repo = str(project.get("repo_path") or "")
    try:
        if not _valid_task_id(task_id):
            outcome, reason = "refused", "task id is not a plain name"
        else:
            cfg = config.section(config.data_dir_of(conn), project["id"], "push")
            outcome, reason = _task_push(project, cfg, branch, config.data_dir_of(conn))
    except Exception as e:  # incl. the timeout and an unreadable integrations.yaml
        outcome, reason = "failed", _exc_text(e)
    if repo:
        reason = reason.replace(repo, "<repo>")
    reason = scrub_paths(reason)
    try:
        db.begin_write(conn)
        audit.record(conn, project["id"], "forge push", "task", str(task_id),
                     {"task": task_id, "step": "push", "outcome": outcome, "reason": reason},
                     actor_type="moshpit", actor_id="moshpit")
        conn.commit()
    except Exception as e:  # the push outcome stands; only the row is missing
        conn.rollback()
        note = scrub_paths(f"audit write failed: {type(e).__name__}")
        reason = f"{reason}; {note}" if reason else note
    return {"ok": outcome in ("ok", "skipped"), "outcome": outcome, "reason": reason}
