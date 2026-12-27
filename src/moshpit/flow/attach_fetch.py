"""The fetch before the state of an existing project: `git fetch` with the person's own access, moving nothing but the
remote-tracking refs. A failure never stops the reading; it is said with the state.

The network step runs in an empty scratch git dir that writes into the project's object store. So the project's git
config is not read there: nothing in it can name a program, another address or a ref to write. From the project only
the remote's address is taken, and only an https or ssh one. From the person: their environment, their ssh, and the
credential, url, http and ssh settings of their global and system git config."""

import os
import re
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from moshpit import gitsafe, sandbox
from moshpit.flow.attach import read_state, top
from moshpit.flow.gitio import git_bytes
from moshpit.privacy import GIT_LOCATION_VARS, NO_PROGRAMS, forge_free_env
from moshpit.safe_read import write_new_under

TIMEOUT_S = 120
MAX_OUTPUT = 4_000_000
_PERSONS_KEYS = ("credential.", "url.", "http.", "core.sshcommand", "ssh.variant")
_REMOTE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)*")
# A host never starts with `-` (ssh would read an option), and `::` (a helper program) fits none of the three.
_HOST = r"([^\s/@:-][^\s/@]*@)?[A-Za-z0-9\[][^\s/@]*"
_ADDRESS = re.compile(rf"https://\S+|ssh://{_HOST}/\S+|{_HOST.replace('/@', '/@:')}:(?![:-])(?!//)\S+")
_UNREACHED = "the remote could not be reached, or it refused the sign-in"


class _NoFetch(Exception):
    """Why nothing was fetched, in words for the person. Never git's output: it can hold an address with a token."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _run(argv: list[str], env: Mapping[str, str], cwd: Path, timeout: float = TIMEOUT_S) -> str:
    """git's output, byte for byte as surrogate escapes: a branch name need not be UTF-8."""
    r = sandbox.run_host_group(argv, cwd=cwd, env=env, timeout=timeout, max_output=MAX_OUTPUT, encoding="latin-1")
    if r.limit == "timeout":
        raise _NoFetch(f"the fetch took more than {timeout} seconds")
    if r.returncode != 0:
        raise _NoFetch(_UNREACHED)
    return r.stdout.encode("latin-1").decode("utf-8", "surrogateescape")


def _in_project(origin: str, repo: Path) -> bool:
    """True for a config file among the project's own files, as written or with its links followed. A path that is not
    absolute is relative to the project."""
    path = repo / os.path.expanduser(origin.removeprefix("file:"))
    return any(Path(p).is_relative_to(repo) for p in (os.path.normpath(path), os.path.realpath(path)))


def _person_env(repo: Path) -> dict[str, str]:
    """The person's environment, with only the allowed settings of their git config, as they apply in `repo`. A file
    of the project that their config includes is the project's text, not theirs."""
    env = {k: v for k, v in forge_free_env().items() if k not in GIT_LOCATION_VARS}
    # cwd "/": a `git` of the project must not be found by a relative entry of PATH
    listed = _run(["git", "-C", str(repo), *NO_PROGRAMS, "config", "--includes", "--show-scope", "--show-origin", "-z",
                   "--list"], env, Path("/")).split("\0")
    env = {k: v for k, v in env.items() if k != "GIT_CONFIG" and not k.startswith("GIT_CONFIG_")}
    env.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
               SSH_ASKPASS_REQUIRE="never")  # nobody is there to answer; the runner gives no terminal either
    own = [(key, value) for scope, origin, entry in zip(listed[0::3], listed[1::3], listed[2::3], strict=False)
           if scope in ("system", "global") and not _in_project(origin, repo)
           for key, _, value in [entry.partition("\n")] if key.startswith(_PERSONS_KEYS)]
    env["GIT_CONFIG_COUNT"] = str(len(own))
    for n, (key, value) in enumerate(own):
        env[f"GIT_CONFIG_KEY_{n}"], env[f"GIT_CONFIG_VALUE_{n}"] = key, value
    return env


def _value(repo: Path, *args: str) -> str:
    """One line git prints about the project, "" when it has none."""
    r = git_bytes(repo, *args)
    return r.stdout.decode("utf-8", "surrogateescape").strip() if r.returncode == 0 else ""


def _remote(repo: Path) -> tuple[str, str]:
    """(name, address) of the current branch's remote, else of `origin`."""
    branch = _value(repo, "symbolic-ref", "--short", "-q", "HEAD")
    name = (_value(repo, "config", "--get", f"branch.{branch}.remote") if branch else "") or "origin"
    if not _REMOTE.fullmatch(name):
        raise _NoFetch("the remote's name is not one moshpit can fetch")
    urls = _value(repo, "config", "--get-all", f"remote.{name}.url").splitlines()
    if not urls:
        raise _NoFetch("there is no remote to fetch from")
    allowed = "file" in gitsafe.EXTRA_PROTOCOLS and urls[0].startswith("file://")  # the test seam
    if not (_ADDRESS.fullmatch(urls[0]) or allowed):
        raise _NoFetch("the remote's address is not an https or ssh one")
    return name, urls[0]


def _tracking(repo: Path, name: str) -> dict[str, tuple[str, bool]]:
    """ref -> (commit, is it a link to another ref) under refs/remotes/<name>/."""
    out = _value(repo, "for-each-ref", "--format=%(if)%(symref)%(then)link%(else)ref%(end) %(refname) %(objectname)",
                 f"refs/remotes/{name}/")
    rows = (line.split(" ") for line in out.splitlines())
    return {ref: (sha, kind == "link") for kind, ref, sha in rows}


def _fetch(repo: Path, timeout: float) -> None:
    if _value(repo, "rev-parse", "--is-shallow-repository") == "true":
        raise _NoFetch("a shallow clone is not fetched")
    if _value(repo, "config", "--get", "extensions.partialclone"):
        raise _NoFetch("a partial clone is not fetched")
    name, url = _remote(repo)
    have = _tracking(repo, name)
    env = _person_env(repo)
    protocols = ("https", "ssh", *gitsafe.EXTRA_PROTOCOLS)
    env["GIT_ALLOW_PROTOCOL"] = ":".join(protocols)
    with tempfile.TemporaryDirectory(prefix="moshpit-fetch-") as tmp:
        scratch = Path(tmp) / "git"
        kind = _value(repo, "rev-parse", "--show-object-format")
        _run(["git", *NO_PROGRAMS, "init", "-q", "--bare", "--template=", f"--object-format={kind}", str(scratch)],
             env, Path(tmp))
        env["GIT_OBJECT_DIRECTORY"] = str(repo.resolve() / ".git" / "objects")
        # What is here already, so that only new objects come over the network. Under names of their own: an old
        # tracking ref `x` must not stand in the way of a new branch `x/y`.
        packed = "".join(f"{sha} refs/have/{sha}\n" for sha in sorted({sha for sha, _ in have.values()}))
        write_new_under(scratch, (), "packed-refs", packed.encode())
        in_scratch = ["git", f"--git-dir={scratch}", *NO_PROGRAMS]
        _run([*in_scratch, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head", "--",
              url, f"+refs/heads/*:refs/remotes/{name}/*"], env, scratch, timeout)
        got = _run([*in_scratch, "for-each-ref", "--format=%(refname) %(objectname)", f"refs/remotes/{name}/"],
                   env, scratch)
    failed = 0
    for ref, sha in (line.split(" ") for line in got.splitlines()):
        old, link = have.get(ref, ("0" * len(sha), False))
        if link or old == sha:  # a link (origin/HEAD) is never written: it could lead to a branch of the person
            continue
        # --no-deref, and the old value: only this ref moves, and only if nobody else moved it meanwhile
        failed += git_bytes(repo, "update-ref", "--no-deref", ref, sha, old).returncode != 0
    if failed:
        raise _NoFetch(f"{failed} remote {'branch' if failed == 1 else 'branches'} could not be updated here")


def fetched_state(repo: Path | str, timeout: float = TIMEOUT_S) -> dict[str, Any]:
    """`read_state` after a fetch. `fetch_problem` is None, or why the numbers can be old."""
    repo, _ = top(repo)
    problem = None
    try:
        _fetch(repo, timeout)
    except _NoFetch as e:
        problem = e.message
    except OSError:
        problem = "the fetch could not be run"
    state = read_state(repo)
    if problem is None:  # FETCH_HEAD is not written: nothing but the tracking refs changes
        state["last_fetch"] = datetime.now(UTC).isoformat()
    return {**state, "fetch_problem": problem}
