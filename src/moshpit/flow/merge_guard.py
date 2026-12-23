"""A merge never replaces files that git does not track: the check before `git merge` in the main checkout.

Git keeps an untracked file, but it treats an ignored one as disposable and replaces it. So moshpit works out what the
merge would write and looks for itself. Paths are bytes here: git allows any name."""

import os
import stat
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from moshpit.flow.gitio import git_bytes
from moshpit.flow.hygiene import display_keys
from moshpit.gates.errors import GateError
from moshpit.privacy import short_reason
from moshpit.worktree import DEFAULT_WORKTREE_DIR

SUBMODULE = b"160000"
ABSENT = b"000000"
DEFINITION = ".moshpit"


@dataclass(frozen=True)
class Change:
    """A path the merge changes in main: the git mode before and after (ABSENT when it is not there)."""
    path: bytes
    old: bytes
    new: bytes


def changes(repo: Path | str, main_sha: str, sha: str) -> list[Change]:
    """What merging commit `sha` into commit `main_sha` changes in the checkout. A merge that conflicts writes files
    too, and undoing it deletes them, so its tree counts as well."""
    r = git_bytes(repo, "merge-tree", "--write-tree", "-z", main_sha, sha)
    if r.returncode not in (0, 1):  # 1: conflicts; the tree is still the first field
        _cannot_tell(r.stderr)
    tree = r.stdout.split(b"\0", 1)[0].decode()
    r = git_bytes(repo, "diff-tree", "-r", "-z", "--raw", "--no-renames", "--ignore-submodules=none", main_sha, tree)
    if r.returncode != 0:
        _cannot_tell(r.stderr)
    fields = r.stdout.split(b"\0")
    out = []
    for meta, path in zip(fields[::2], fields[1::2], strict=False):  # the list ends with an empty field
        old, new = meta.lstrip(b":").split()[:2]
        # A file git moves aside in a conflict is named after its side: main is HEAD in the real merge.
        out.append(Change(path.replace(b"~" + main_sha.encode(), b"~HEAD"), old, new))
    return out


def _cannot_tell(stderr: bytes) -> None:
    raise GateError(409, "MERGE_CHECK_ERROR", "git cannot work out what this merge would change: "
                    + short_reason(stderr.decode(errors="replace")))


def _plain(name: str) -> str:
    """One spelling for names a disk can take as the same: letter case and Unicode form do not count."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", name).casefold())


def moshpit_paths(found: list[Change], worktree_dir: str) -> list[str]:
    """The changed paths that belong to moshpit: the worktree folder (the default one and the project's), and the
    definition folder as anything but a plain folder with that name. Files in the definition folder are fine."""
    roots = [_plain(d).split("/") for d in (DEFAULT_WORKTREE_DIR, worktree_dir) if d]
    out = []
    for c in found:
        name = c.path.decode(errors="replace")
        parts = _plain(name).split("/")
        written = c.new != ABSENT
        in_root = any(parts[:len(r)] == r or (written and r[:len(parts)] == parts) for r in roots)
        not_a_folder = parts == [DEFINITION]
        other_spelling = parts[0] == DEFINITION and name.split("/")[0] != DEFINITION
        if in_root or (written and (not_a_folder or other_spelling)):
            out.append(name)
    return out


def moshpit_paths_message(paths: list[str]) -> str:
    return (f"the branch changes paths that moshpit keeps for itself: {', '.join(display_keys(paths))}; "
            "remove them from the branch and commit")


def in_the_way(repo: Path | str, main_sha: str, found: list[Change]) -> list[str]:
    """The paths on disk that main does not track and the merge would replace. Reads only, follows no link."""
    r = git_bytes(repo, "ls-tree", "-r", "-z", main_sha)
    if r.returncode != 0:
        _cannot_tell(r.stderr)
    tracked: set[bytes] = set()
    submodules: set[bytes] = set()
    for line in r.stdout.split(b"\0")[:-1]:
        meta, path = line.split(b"\t", 1)
        (submodules if meta.startswith(SUBMODULE) else tracked).add(path)
    top = os.fsencode(repo)
    out: dict[bytes, None] = {}  # a set that keeps the order
    for c in found:
        if c.new == ABSENT or c.old == c.new == SUBMODULE:  # git deletes tracked files only; a new submodule commit
            continue                                         # does not touch the submodule's folder
        parts = c.path.split(b"/")
        for i in range(1, len(parts) + 1):
            here = b"/".join(parts[:i])
            hit = _untracked_at(top, here, tracked, submodules, whole=i == len(parts))
            if hit is not None:
                out[hit] = None
            if hit is not None or here in tracked:  # a tracked file or link that becomes a folder: nothing is below it
                break
    return [p.decode(errors="replace") for p in out]


def _untracked_at(top: bytes, path: bytes, tracked: set[bytes], submodules: set[bytes], *, whole: bool) -> bytes | None:
    """The first thing at `path` that main does not track, or None. A plain folder counts only when `whole`: then the
    merge puts something else in its place. What cannot be read counts as untracked."""
    full = os.path.join(top, path)
    try:
        if not stat.S_ISDIR(os.lstat(full).st_mode):
            return None if path in tracked else path
    except FileNotFoundError:
        return None
    except OSError:
        return path
    todo = [path] if whole or path in submodules else []
    while todo:
        folder = todo.pop()
        try:
            with os.scandir(os.path.join(top, folder)) as it:
                entries = sorted((e.name, e.is_dir(follow_symlinks=False)) for e in it)
        except OSError:
            return folder
        for name, is_dir in entries:
            p = os.path.join(folder, name)
            if folder in submodules or not (is_dir or p in tracked):
                return p
            if is_dir:
                todo.append(p)
    return None


class MergeRefused(GateError):
    """The merge would replace something git does not track, or a path of moshpit. Nothing was merged."""


class MoshpitPaths(MergeRefused):
    """The branch changes a path of moshpit: only the builder can fix it, in the branch."""


def check(repo: Path | str, main_sha: str, sha: str, worktree_dir: str, tid: str) -> None:
    """Refuse a merge that would replace something git does not track. Call it under REPO_LOCK, right before the merge
    of the same commits. It changes nothing in the checkout."""
    found = changes(repo, main_sha, sha)
    paths = moshpit_paths(found, worktree_dir)
    if paths:
        raise MoshpitPaths(409, "MERGE_HYGIENE", f"task {tid}: {moshpit_paths_message(paths)}")
    paths = in_the_way(repo, main_sha, found)
    if paths:
        raise MergeRefused(409, "MERGE_BLOCKED", f"task {tid}: the project folder has files that git does not track "
                           f"where this merge writes: {', '.join(display_keys(paths))}. Nothing was merged or changed. "
                           "Move them somewhere else, then retry the merge")
