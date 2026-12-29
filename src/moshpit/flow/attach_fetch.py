"""The fetch before the state of an existing project: `git fetch` with the person's own access, moving nothing but the
remote-tracking refs. A failure never stops the reading; it is said with the state.

The network step runs in an empty scratch git dir, so the project's git config is not read there: nothing in it can
name a program, another address or a ref to write. From the project only the remote's address is taken (https or ssh),
and its fetch refspec, which is only compared with the default one. From the person: their environment, their ssh, and
the credential, url, http, ssh and fsck settings of their global and system git config."""

import contextlib
import os
import re
import secrets
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from moshpit import gitsafe
from moshpit.flow.attach import read_state, top
from moshpit.flow.gitio import git_bytes
from moshpit.privacy import GIT_LOCATION_VARS, forge_free_env
from moshpit.safe_read import ReadError, make_dirs_under, rename_under, rmtree_under, write_new_under

TIMEOUT_S = 120
MAX_OUTPUT = 4_000_000
# Not handed on. The ask programs would open a window for a host that the repository names; the ref format would make
# the scratch git dir ignore the file this module writes into it.
_NOT_HANDED_ON = (*GIT_LOCATION_VARS, "GIT_ASKPASS", "SSH_ASKPASS", "GIT_DEFAULT_REF_FORMAT")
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


def _text(raw: bytes) -> str:
    """git's output, byte for byte as surrogate escapes: a branch name need not be UTF-8. Lines end at "\\n" only: a
    branch name may hold U+2028 and other characters that `splitlines` and `strip` take for line ends."""
    return raw.decode("utf-8", "surrogateescape")


def _lines(text: str) -> list[str]:
    return [line for line in text.split("\n") if line]


class _Limit:
    """One time limit for the steps that wait for the remote and the one that moves the refs."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        self._end = time.monotonic() + seconds

    def left(self) -> float:
        return self._end - time.monotonic()

    def over(self) -> _NoFetch:
        return _NoFetch(f"the fetch took more than {self.seconds} seconds")


def _run(args: list[str], env: Mapping[str, str], cwd: Path, limit: _Limit | None = None,
         data: bytes | None = None) -> str:
    """`git <args>`. `limit`: for a step under the fetch's time limit. Another step has the default time of its own."""
    seconds = limit.left() if limit else TIMEOUT_S
    if limit and seconds <= 0:  # no time left: nothing starts, and the person is told that the time ran out
        raise limit.over()
    try:
        r = gitsafe.run_as_person(args, env, cwd, timeout=seconds, max_output=MAX_OUTPUT, input=data,
                                  encoding="latin-1")
    except gitsafe.RunnerTimeout:
        raise (limit or _Limit(TIMEOUT_S)).over() from None
    except gitsafe.RunnerError:
        raise _NoFetch("the fetch could not be run") from None
    if r.returncode != 0:
        raise _NoFetch(_UNREACHED)
    return _text(r.stdout.encode("latin-1"))


def _in_project(origin: str, roots: Sequence[Path]) -> bool:
    """True for a config file among the project's own files. `roots` are the project's folder as the caller named it
    and with its links followed; the file is compared both as written and with its links followed. A path that is not
    absolute is relative to the project."""
    path = roots[0] / os.path.expanduser(origin.removeprefix("file:"))
    forms = (Path(os.path.normpath(path)), Path(os.path.realpath(path)))
    return any(form.is_relative_to(root) for form in forms for root in roots)


def _person_env(roots: Sequence[Path]) -> dict[str, str]:
    """The person's environment, with only the allowed settings of their git config, as they apply in the project. A
    file of the project that their config includes is the project's text, not theirs."""
    env = {k: v for k, v in forge_free_env().items() if k not in _NOT_HANDED_ON}
    # cwd "/": a `git` of the project must not be found by a relative entry of PATH
    listed = _run(["-C", str(roots[-1]), "config", "--includes", "--show-scope", "--show-origin", "-z", "--list"],
                  env, Path("/")).split("\0")
    env = {k: v for k, v in env.items() if k != "GIT_CONFIG" and not k.startswith("GIT_CONFIG_")}
    env.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
               SSH_ASKPASS_REQUIRE="never")  # nobody is there to answer; the runner gives no terminal either
    own = [(key, value if separator else "true")  # a key with no value means true; an empty value stays empty
           for scope, origin, entry in zip(listed[0::3], listed[1::3], listed[2::3], strict=False)
           if scope in ("system", "global") and not _in_project(origin, roots)
           for key, separator, value in [entry.partition("\n")] if key.startswith(gitsafe.PERSONS_KEYS)]
    env["GIT_CONFIG_COUNT"] = str(len(own))
    for n, (key, value) in enumerate(own):
        env[f"GIT_CONFIG_KEY_{n}"], env[f"GIT_CONFIG_VALUE_{n}"] = key, value
    return env


def _value(repo: Path, *args: str) -> str:
    """What git prints about the project, without the last line end; "" when it has none."""
    r = git_bytes(repo, *args)
    return _text(r.stdout).removesuffix("\n") if r.returncode == 0 else ""


def _remote(repo: Path, branch: str) -> tuple[str, str]:
    """(name, address) of the current branch's remote, else of `origin`."""
    name = (_value(repo, "config", "--get", f"branch.{branch}.remote") if branch else "") or "origin"
    if not _REMOTE.fullmatch(name):
        raise _NoFetch("the remote's name is not one moshpit can fetch")
    urls = _lines(_value(repo, "config", "--get-all", f"remote.{name}.url"))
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
    rows = (line.split(" ") for line in _lines(out))
    return {ref: (sha, kind == "link") for kind, ref, sha in rows}


def _refspecs(repo: Path, name: str, have: Mapping[str, tuple[str, bool]], in_scratch: list[str], url: str,
              env: Mapping[str, str], limit: _Limit) -> list[str]:
    """What to fetch. With the default refspec, every branch. With another one (a single-branch clone, say) the person
    limited the project on purpose: only the branches that have a tracking ref here, and are still on the remote. The
    project's value is only compared, never handed to git."""
    every = f"refs/heads/*:refs/remotes/{name}/*"
    if _lines(_value(repo, "config", "--get-all", f"remote.{name}.fetch")) in ([every], [f"+{every}"]):
        return [f"+{every}"]
    listed = _run([*in_scratch, "ls-remote", "--heads", "--", url], env, Path("/"), limit)
    offered = {line.partition("\t")[2] for line in _lines(listed)}
    prefix = f"refs/remotes/{name}/"
    return [f"+refs/heads/{ref.removeprefix(prefix)}:{ref}" for ref, (_, link) in have.items()
            if not link and f"refs/heads/{ref.removeprefix(prefix)}" in offered]


def _keep_packs(objects: Path, scratch_objects: str) -> None:
    """Move the packs of a finished fetch into the project's object store. The index goes last: git reads a pack only
    once its index is there."""
    made = sorted((objects / scratch_objects / "pack").glob("pack-*"), key=lambda f: f.suffix == ".idx")
    make_dirs_under(objects, ("pack",))
    for file in made:
        if file.suffix != ".keep":
            rename_under(objects, (scratch_objects, "pack"), file.name, ("pack",))


@contextlib.contextmanager
def _own_folder(objects: Path) -> Iterator[Path]:
    """A new folder in the object store, removed on the way out. The name starts with `tmp_`: should moshpit itself
    die, `git prune` takes it away."""
    name = f"tmp_moshpit_{secrets.token_hex(8)}"
    make_dirs_under(objects, (name,))
    try:
        yield objects / name
    finally:
        rmtree_under(objects, (), name)


def _download(repo: Path, roots: Sequence[Path], name: str, url: str, have: Mapping[str, tuple[str, bool]],
              limit: _Limit) -> dict[str, str]:
    """Fetch the objects into the project and return ref -> commit of what the remote has. No ref of the project
    moves. The objects go to a folder of their own first, which is removed however the fetch ends."""
    env = _person_env(roots)
    protocols = ("https", "ssh", *gitsafe.EXTRA_PROTOCOLS)
    env["GIT_ALLOW_PROTOCOL"] = ":".join(protocols)
    objects = repo / ".git" / "objects"
    kind = _value(repo, "rev-parse", "--show-object-format")
    with tempfile.TemporaryDirectory(prefix="moshpit-fetch-") as tmp, _own_folder(objects) as new_objects:
        scratch = Path(tmp) / "git"
        _run(["init", "-q", "--bare", "--template=", f"--object-format={kind}", str(scratch)], env, Path(tmp))
        in_scratch = [f"--git-dir={scratch}", "-c", "fetch.unpackLimit=1"]  # always a pack
        refspecs = _refspecs(repo, name, have, in_scratch, url, env, limit)
        if not refspecs:
            return {}
        env["GIT_OBJECT_DIRECTORY"] = str(new_objects)
        write_new_under(new_objects, ("info",), "alternates", os.fsencode(f"{objects}\n"))  # read what is here
        # What is here already, so that only new objects come over the network. Under names of their own: an old
        # tracking ref `x` must not stand in the way of a new branch `x/y`.
        packed = "".join(f"{sha} refs/have/{sha}\n" for sha in sorted({sha for sha, _ in have.values()}))
        write_new_under(scratch, (), "packed-refs", packed.encode())
        _run([*in_scratch, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head", "--",
              url, *refspecs], env, scratch, limit)
        got = _run([*in_scratch, "for-each-ref", "--format=%(refname) %(objectname)", f"refs/remotes/{name}/"],
                   env, scratch)
        _keep_packs(objects, new_objects.name)
    return dict(line.split(" ") for line in _lines(got))


def _linked(git_dir: Path, ref: str) -> bool:
    """True when a link stands anywhere on the way to the ref or to its log: git would write through it, maybe into a
    branch of the person."""
    for path in (git_dir, git_dir / "logs"):
        for part in ("", *ref.split("/")):
            path = path / part
            if path.is_symlink():
                return True
    return False


def _update(repo: Path, changes: list[tuple[str, str, str]], limit: _Limit) -> int:
    """Move each ref from its old commit to the new one, in what is left of the time limit. Returns how many did not
    move. One transaction for all; it fails as a whole, so after a failure they go one by one."""
    env = gitsafe.host_env(repo)
    # --no-deref, and the old value: only this ref moves, and only if nobody else moved it meanwhile
    command = ["-C", str(repo), *gitsafe.no_programs(repo), "update-ref", "--no-deref"]

    def moved(args: list[str], data: bytes | None = None) -> bool:
        try:
            _run([*command, *args], env, Path("/"), limit, data)
        except _NoFetch:
            return False
        return True

    batch = "".join(f"update {ref}\0{new}\0{old}\0" for ref, new, old in changes)
    if not changes or moved(["--stdin", "-z"], batch.encode("utf-8", "surrogateescape")):
        return 0
    return sum(not moved([ref, new, old]) for ref, new, old in changes)


def _fetch(roots: Sequence[Path], timeout: float) -> None:
    repo = roots[-1]
    if _value(repo, "rev-parse", "--is-shallow-repository") == "true":
        raise _NoFetch("a shallow clone is not fetched")
    if _value(repo, "config", "--get", "extensions.partialclone"):
        raise _NoFetch("a partial clone is not fetched")
    if (repo / ".git" / "objects").is_symlink():  # the new objects would be written where it leads
        raise _NoFetch("the repository's objects folder is a link, so nothing was fetched")
    # the full ref name: git's short form of a name that a tag shares is longer
    branch = _value(repo, "symbolic-ref", "-q", "HEAD").removeprefix("refs/heads/")
    name, url = _remote(repo, branch)
    have = _tracking(repo, name)
    limit = _Limit(timeout)
    got = _download(repo, roots, name, url, have, limit)
    changes, refused = [], 0
    for ref, sha in got.items():
        old, link = have.get(ref, ("0" * len(sha), False))
        if old == sha:
            continue
        if link or _linked(repo / ".git", ref):  # a link is never written: it could lead to a branch of the person
            refused += 1
        else:
            changes.append((ref, sha, old))
    failed = refused + _update(repo, changes, limit)
    if failed:
        raise _NoFetch(f"{failed} remote {'branch' if failed == 1 else 'branches'} could not be updated here")
    upstream = _value(repo, "for-each-ref", "--format=%(upstream)", f"refs/heads/{branch}") if branch else ""
    if upstream and upstream not in got:  # what `ahead` and `behind` are counted from is as old as before
        raise _NoFetch("the current branch's upstream was not fetched")


def fetched_state(repo: Path | str, timeout: float = TIMEOUT_S) -> dict[str, Any]:
    """`read_state` after a fetch. `fetch_problem` is None, or why the numbers can be old."""
    named = Path.cwd() / top(repo)[0]  # as given: cutting `..` as text could name another folder than `top` checked
    resolved = named.resolve()
    problem = None
    try:
        _fetch((named, resolved), timeout)
    except _NoFetch as e:
        problem = e.message
    except (OSError, ReadError):
        problem = "the fetch could not be run"
    state = read_state(resolved)
    if problem is None:  # FETCH_HEAD is not written: nothing but the tracking refs changes
        state["last_fetch"] = datetime.now(UTC).isoformat()
    return {**state, "fetch_problem": problem}
