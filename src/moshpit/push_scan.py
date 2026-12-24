"""The credential scan of the commits a task push would send: every commit in `base..sha`, read in the mirror. `base`
is a commit seen on the server's main, never the mirror's own main: that one can hold commits the server lacks.

A push cannot be taken back, so each commit is read on its own: a credential that a later commit removes would still
leave. For each commit it reads the whole commit object (message, names, every header), the names of the files the
commit adds or changes, and the lines it adds. A line or name that a merge commit takes over from one of its parents
is not new there: that parent is in the range, or on the server.

The patterns are the seat credential patterns of `flow/hygiene.py` and the key shapes of `privacy.key_kinds`, no others:
a password or a key without a fixed shape is not found. There is no allow list. Out of scope: a credential that is
encoded, compressed or split over lines. A scan that cannot finish raises `ScanFailed`: the caller must not push.
"""

import re
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

from moshpit import gitsafe
from moshpit.flow.hygiene import seat_credential_hits
from moshpit.privacy import key_kinds

MAX_OUTPUT = 32_000_000  # bytes git may print for one push; more is refused, not cut
MAX_COMMITS = 2000  # each is read by a git call of its own

_SECTION = re.compile(r"([0-9a-f]{40})((?: [0-9a-f]{40})*) ?")  # `%H %P`: the commit and its parents
_SHA = re.compile(r"[0-9a-f]{40}")
_Found = set[tuple[str, str]]  # (pattern, the name or line it is in)


class Hit(NamedTuple):
    pattern: str  # the name of the pattern, never the text it matched
    commit: str


class ScanFailed(Exception):
    """The commits could not be read in full. The text is fixed: no path, no output of git."""
    TEXT = "the commits could not be checked for credentials"
    TOO_LARGE = "the commits are too large to be checked for credentials"


def _git(mirror: Path, *args: str, refs: list[str], max_output: int) -> str:
    try:
        r = gitsafe.run_mirror(mirror, *args, refs=refs, max_output=max_output)
    except gitsafe.OutputTooLarge:
        raise ScanFailed(ScanFailed.TOO_LARGE) from None
    except (gitsafe.RunnerError, OSError):
        raise ScanFailed(ScanFailed.TEXT) from None
    if r.returncode != 0:
        raise ScanFailed(ScanFailed.TEXT)
    return r.stdout


def _hits(text: str) -> list[str]:
    return seat_credential_hits(text) or key_kinds(text)


def _new_text(diff: list[str]) -> Iterator[str]:
    """The names of the files a diff adds or changes, and its added lines. Without context lines, every line of a hunk
    starts with `+`, `-` or a backslash, so file content cannot pass for a header."""
    name = ""
    in_hunk = False
    for line in diff:
        if line.startswith("diff --git "):
            yield name
            name, in_hunk = line, False
        elif line.startswith("@@ "):  # its tail quotes an unchanged line
            in_hunk = True
        elif in_hunk:
            if line.startswith("+"):
                yield line[1:]
        elif line.startswith("deleted file mode "):
            name = ""
    yield name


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
    for given in (sha,) if base is None else (sha, base):  # a name can move, a range or a tree reads less: "no hit"
        if not _SHA.fullmatch(given) or _git(mirror, "cat-file", "-t", refs=[given], max_output=max_output) != "commit\n":
            raise ScanFailed(ScanFailed.TEXT)
    # -m: without it git prints no diff for a merge commit. --text: else a NUL byte hides a file's content.
    log = _git(mirror, "log", "-p", "-m", "--text", "--no-renames", "-U0", "--no-color", "--format=%H %P",
               refs=[sha if base is None else f"{base}..{sha}"], max_output=max_output)
    parents: dict[str, int] = {}
    found: dict[str, list[_Found]] = {}
    for commit, count, diff in _sections(log):
        parents[commit] = count
        found.setdefault(commit, []).append({(p, text) for text in _new_text(diff) for p in _hits(text)})
    if len(parents) > max_commits:
        raise ScanFailed(ScanFailed.TOO_LARGE)
    left = max_output  # for all the commit objects together
    for commit, count in parents.items():
        # cat-file gives the bytes as stored; log cuts a message at a NUL and converts it from its declared encoding.
        stored = _git(mirror, "cat-file", "-p", refs=[commit], max_output=max(left, 1))
        left -= len(stored)
        for pattern in _hits(stored):
            return Hit(pattern, commit)
        if len(found[commit]) < count:
            continue  # the merge equals one of its parents: git prints no diff against that one
        for pattern, _ in sorted(set.intersection(*found[commit])):
            return Hit(pattern, commit)
    return None
