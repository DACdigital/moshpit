"""The credential scan of the commits a task push would send: every commit in `base..sha`, read in the mirror
(`find_credential`), and of the commits a merge would bring to main, read from the objects of the project's clone
(`find_in_clone`; nothing else of its git folder counts). `base` is a commit seen on the server's main, never the
mirror's own main: that one can hold commits the server lacks.

A push cannot be taken back, so each commit is read on its own: a credential that a later commit removes would still
leave. For each commit it reads the whole commit object (message, names, every header), the names of the files the
commit adds or changes, and the lines it adds. A line or name that a merge commit takes over from one of its parents
is not new there: that parent is in the range, or on the server.

The patterns are the seat token of `flow/hygiene.py` and the key shapes of `privacy.key_kinds`, no others:
a password or a key without a fixed shape is not found. There is no allow list. Out of scope: a credential that is
encoded, compressed or split over lines. A scan that cannot finish raises `ScanFailed`: the caller must not push.
"""

import re
from collections.abc import Callable, Iterator
from pathlib import Path
from time import monotonic
from typing import NamedTuple, Protocol

from moshpit import gitsafe
from moshpit.flow.hygiene import SEAT_TOKEN_VALUE
from moshpit.privacy import key_kinds

MAX_OUTPUT = 32_000_000  # bytes git may print for one push; more is refused, not cut
MAX_COMMITS = 2000  # each is read by a git call of its own
TIME_LIMIT_S = 120  # for all git calls of one scan
CLONE_TIME_LIMIT_S = 15  # the scan before a merge holds the database lock, and other writers give up after 30 s

_SECTION = re.compile(r"([0-9a-f]{40})((?: [0-9a-f]{40})*) ?")  # `%H %P`: the commit and its parents
_SHA = re.compile(r"[0-9a-f]{40}")


class Hit(NamedTuple):
    pattern: str  # the name of the pattern, never the text it matched
    commit: str


class Finding(NamedTuple):
    pattern: str
    commit: str
    file: str  # as git writes the name; "" when it is in the commit itself: its message or a name in it
    in_name: bool = False  # the name of the file has it


class ScanFailed(Exception):
    """The commits could not be read in full. The text is fixed: no path, no output of git."""
    TEXT = "the commits could not be checked for credentials"
    TOO_LARGE = "the commits are too large to be checked for credentials"
    TOO_LONG = "the check of the commits for credentials took too long"

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class _Git(Protocol):
    """A git call in one repo: its output, never cut. Raises ScanFailed."""

    def __call__(self, *args: str, refs: list[str], max_output: int) -> str: ...


class _Done(Protocol):
    """What a runner of `gitsafe` gives back: this module starts no process itself."""
    returncode: int
    stdout: str


def _git(run: Callable[..., _Done], repo: Path | str, limit: float) -> _Git:
    """The git calls of one scan, by a runner that kills git at its limits. All calls share the one time limit."""
    end = monotonic() + limit

    def call(*args: str, refs: list[str], max_output: int) -> str:
        left = end - monotonic()
        if left <= 0:
            raise ScanFailed(ScanFailed.TOO_LONG)
        try:
            r = run(repo, *args, refs=refs, timeout=left, max_output=max_output)
        except gitsafe.OutputTooLarge:
            raise ScanFailed(ScanFailed.TOO_LARGE) from None
        except gitsafe.RunnerTimeout:
            raise ScanFailed(ScanFailed.TOO_LONG) from None
        except (gitsafe.RunnerError, OSError, ValueError):  # ValueError: not the main checkout of a repo
            raise ScanFailed(ScanFailed.TEXT) from None
        if r.returncode != 0:
            raise ScanFailed(ScanFailed.TEXT)
        return r.stdout
    return call


def _hits(text: str) -> list[str]:
    """Of the seat credentials only a token counts here. A name (the variable, the file) is no secret, and a commit that
    has one cannot be repaired; `flow/hygiene.py` checks the final diff for names."""
    return ["seat token value"] if SEAT_TOKEN_VALUE.search(text) else key_kinds(text)


def credential_in(text: str) -> str | None:
    """The kind of a credential in a text that is about to leave, by the rules of the push, or None."""
    return next(iter(_hits(text)), None)


def _new_text(diff: list[str]) -> Iterator[tuple[str, str]]:
    """(header, text) for the names of the files a diff adds or changes, which are the header, and for its added lines. Without context lines, every line of a hunk
    starts with `+`, `-` or a backslash, so file content cannot pass for a header."""
    name = head = ""
    in_hunk = False
    for line in diff:
        if line.startswith("diff --git "):
            yield name, name
            name, head, in_hunk = line, line, False
        elif line.startswith("@@ "):  # its tail quotes an unchanged line
            in_hunk = True
        elif in_hunk:
            if line.startswith("+"):
                yield head, line[1:]
        elif line.startswith("deleted file mode "):
            name = ""
    yield name, name


def _file(header: str) -> str:
    """The name in `diff --git a/<name> b/<name>`. Renames are off, so it is there twice."""
    names = header.removeprefix("diff --git ")
    return names[:len(names) // 2].strip('"').removeprefix("a/")


def _sections(log: str) -> Iterator[tuple[str, int, list[str]]]:
    """(commit, number of parents, diff lines) for each diff of the log; a merge commit has one per parent."""
    commit, parents = "", 0
    diff: list[str] = []
    for line in log.split("\n"):  # not splitlines: a carriage return inside a line would start a "new" one
        head = _SECTION.fullmatch(line)
        if head:
            if commit:
                yield commit, parents, diff
            commit, parents, diff = head[1], len(head[2].split()), []
        else:
            diff.append(line)
    if commit:
        yield commit, parents, diff


def find_credential(mirror: Path, base: str | None, sha: str, *, max_output: int = MAX_OUTPUT,
                    max_commits: int = MAX_COMMITS) -> Hit | None:
    """The first credential in the commits of `base..sha` (two full shas), or None. Raises ScanFailed, also over a
    limit. What `base` holds is not read, so it must be a commit the server has; None reads the whole history."""
    return _find(_git(gitsafe.run_mirror, mirror, TIME_LIMIT_S), base, sha, max_output, max_commits)


def find_in_clone(repo: Path | str, base: str, sha: str, *, max_output: int = MAX_OUTPUT,
                  max_commits: int = MAX_COMMITS) -> Hit | None:
    """`find_credential` for a merge: the commits of the task branch that main does not have."""
    return _find(_git(gitsafe.run_objects, repo, CLONE_TIME_LIMIT_S), base, sha, max_output, max_commits)


def credentials_in_clone(repo: Path | str, base: str, sha: str, *, max_output: int = MAX_OUTPUT,
                         max_commits: int = MAX_COMMITS) -> Iterator[Finding]:
    """Every credential that `find_in_clone` looks for, for a warning. Raises ScanFailed when it is read."""
    return _findings(_git(gitsafe.run_objects, repo, CLONE_TIME_LIMIT_S), base, sha, max_output, max_commits)


def _find(git: _Git, base: str | None, sha: str, max_output: int, max_commits: int) -> Hit | None:
    first = next(_findings(git, base, sha, max_output, max_commits), None)
    return Hit(first.pattern, first.commit) if first else None


def _findings(git: _Git, base: str | None, sha: str, max_output: int, max_commits: int) -> Iterator[Finding]:
    for given in (sha,) if base is None else (sha, base):  # a name can move, a range or a tree reads less: "no hit"
        if not _SHA.fullmatch(given) or git("cat-file", "-t", refs=[given], max_output=max_output) != "commit\n":
            raise ScanFailed(ScanFailed.TEXT)
    # -m: without it git prints no diff for a merge commit. --text: else a NUL byte hides a file's content.
    log = git("log", "-p", "-m", "--text", "--no-renames", "-U0", "--no-color", "--format=%H %P",
               refs=[sha if base is None else f"{base}..{sha}"], max_output=max_output)
    parents: dict[str, int] = {}
    found: dict[str, list[dict[tuple[str, str], list[str]]]] = {}  # per parent: (pattern, the name or line) and its files
    for commit, count, diff in _sections(log):
        parents[commit] = count
        new: dict[tuple[str, str], list[str]] = {}
        for head, text in _new_text(diff):
            for p in _hits(text):
                new.setdefault((p, text), []).append(head)
        found.setdefault(commit, []).append(new)
    if log.strip() and not parents:  # an output of another form is no "nothing found"
        raise ScanFailed(ScanFailed.TEXT)
    if len(parents) > max_commits:
        raise ScanFailed(ScanFailed.TOO_LARGE)
    left = max_output  # for all the commit objects together
    for commit, count in parents.items():
        # cat-file gives the bytes as stored; log cuts a message at a NUL and converts it from its declared encoding.
        stored = git("cat-file", "-p", refs=[commit], max_output=max(left, 1))
        left -= len(stored)
        for pattern in _hits(stored):
            yield Finding(pattern, commit, "")
        if len(found[commit]) < count:
            continue  # the merge equals one of its parents: git prints no diff against that one
        for pattern, text in sorted(set.intersection(*(set(new) for new in found[commit]))):
            for head in dict.fromkeys(found[commit][0][pattern, text]):
                yield Finding(pattern, commit, _file(head), text == head)
