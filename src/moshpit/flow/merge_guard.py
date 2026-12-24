"""What a merge would change in main: the check before `git merge` that it replaces no file git does not track, and the
files in it that only a person may approve (`config_changes`).

Git keeps an untracked file, but it treats an ignored one as disposable and replaces it. So moshpit works out what the
merge would write and looks for itself. Paths are bytes here: git allows any name."""

import hashlib
import os
import stat
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from moshpit.flow.gitio import git_bytes
from moshpit.flow.hygiene import display_keys
from moshpit.gates.errors import GateError
from moshpit.privacy import secret_line, short_reason, unseen
from moshpit.worktree import DEFAULT_WORKTREE_DIR

SUBMODULE = b"160000"
ABSENT = b"000000"
LINK = b"120000"
DEFINITION = ".moshpit"

# A merge that changes a file in the definition folder needs a person, whatever the approval mode: these files decide what
# the agents are told and may run, and agents are told to open the folder. There are no exceptions: moshpit commits its
# own records on main, not on a task branch.
# tests/test_cli_project_files.py pins what the CLI loads by itself from the rest of the project: nothing.
CONFIG_NAMES = ("mcp.json", ".mcp.json")  # in any folder
DIFF_LINES, DIFF_CHARS = 400, 20_000  # what the card shows of such a change; it names the files that do not fit


@dataclass(frozen=True)
class Change:
    """A path the merge changes in main: the git mode before and after (ABSENT when it is not there)."""
    path: bytes
    old: bytes
    new: bytes
    content: bytes = b""  # git's ids of the content before and after


@dataclass(frozen=True)
class Preview:
    """What a merge would do, worked out without touching the checkout."""
    changes: list[Change]
    tree: str  # git's id of the merged tree
    conflict: bool
    files: list[str]  # the files in conflict
    reason: str  # git's first CONFLICT line


def preview(repo: Path | str, main_sha: str, sha: str) -> Preview:
    """What merging commit `sha` into commit `main_sha` would do."""
    code, out = _read(repo, "merge-tree", "--write-tree", "--name-only", "-z", main_sha, sha, ok=(0, 1))  # 1: conflicts
    tree, *rest = out.split(b"\0")
    _, diff = _read(repo, "diff-tree", "-r", "-z", "--raw", "--no-renames", "--ignore-submodules=none", main_sha,
                    tree.decode())
    fields = diff.split(b"\0")
    changes = []
    for meta, path in zip(fields[::2], fields[1::2], strict=False):  # the list ends with an empty field
        old, new, before, after = meta.lstrip(b":").split()[:4]
        changes.append(Change(path, old, new, before + b" " + after))
    if code == 0:
        return Preview(changes, tree.decode(), False, [], "")
    end = rest.index(b"")  # the files in conflict, an empty field, then the messages
    files = [f.decode(errors="replace") for f in rest[:end]]
    # A file git would move aside is listed as `name~<commit>`, which is not on disk: show the name.
    files = list(dict.fromkeys(f.split(f"~{main_sha}")[0].split(f"~{sha}")[0] for f in files))
    return Preview(changes, tree.decode(), True, files, _conflict_line(rest[end + 1:]))


def _conflict_line(fields: list[bytes]) -> str:
    """The first message about a conflict. Each message is: a count, that many paths, its kind, its text."""
    at = 0
    while at < len(fields) and fields[at].isdigit():
        kind, text = fields[at + int(fields[at]) + 1:][:2]
        if kind.startswith(b"CONFLICT"):
            return text.decode(errors="replace")
        at += int(fields[at]) + 3
    return ""


def _read(repo: Path | str, *args: str, ok: tuple[int, ...] = (0,)) -> tuple[int, bytes]:
    """(exit code, output) of a git read."""
    r = git_bytes(repo, *args)
    if r.returncode not in ok:  # what cannot be worked out is not merged
        raise GateError(409, "MERGE_CHECK_ERROR", "git cannot work out what this merge would change: "
                        + short_reason(r.stderr.decode(errors="replace")))
    return r.returncode, r.stdout


def _plain(name: str) -> str:
    """One spelling for names a disk can take as the same: letter case and Unicode form do not count."""
    return unicodedata.normalize("NFC", name.casefold())


def moshpit_paths(found: list[Change], worktree_dir: str) -> list[str]:
    """The changed paths that belong to moshpit: the worktree folder (the default one and the project's), and the
    definition folder as anything but a plain folder with that name. Files in the definition folder are fine."""
    roots = [_plain(d).split("/") for d in (DEFAULT_WORKTREE_DIR, worktree_dir)]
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


@dataclass(frozen=True)
class ConfigChange:
    """The changes of a merge that only a person may approve. `digest` names their exact content, `diff` is what the
    card shows of it, and `cut` names the files it does not show in full."""
    files: list[str]
    digest: str
    diff: str
    cut: list[str]

    def payload(self) -> dict:
        """What the merge gate carries; {} when there is nothing."""
        return {"config_changed": self.files, "config_digest": self.digest, "config_diff": self.diff,
                "config_cut": self.cut} if self.files else {}


def _is_config(path: bytes) -> bool:
    """True for the definition folder, for mcp.json, and for anything inside them: a folder can take the place of a
    file."""
    parts = _plain(path.decode(errors="replace")).split("/")
    return parts[0] == DEFINITION or any(p in CONFIG_NAMES for p in parts)


def _shown(line: str) -> str:
    """A line of a diff for a person to approve. An agent wrote it, so nothing is hidden without a word: a character
    nobody can see is shown as its code, and a line with a key or a home folder says that it is left out."""
    line = "".join(f"<U+{ord(c):04X}>" if unseen(c) else c for c in line)
    return line[:1] + "[this line is not shown: it has a key, a login or a home folder]" if secret_line(line) else line


def _diff(repo: Path | str, main_sha: str, tree: str, changes: list[Change]) -> tuple[str, list[str]]:
    """(the changed lines, the names of the files that do not fit). Whole lines only. An attribute of the project
    can call a file binary, which hides its lines, so all of it counts as text."""
    out: list[str] = []
    room = DIFF_CHARS
    for i, c in enumerate(changes):
        raw = _read(repo, "diff-tree", "-r", "-p", "-U3", "--text", "--no-renames", "--ignore-submodules=none",
                    main_sha, tree, "--", os.fsdecode(c.path))[1]
        for line in raw.decode(errors="backslashreplace").removesuffix("\n").split("\n"):
            if line.startswith("index "):  # ids for git; a line of the file starts with a space, + or -
                continue
            line = _shown(line) if len(line) < room else line
            room -= len(line) + 1
            if room < 0 or len(out) == DIFF_LINES:
                return "\n".join(out), display_keys([x.path.decode(errors="replace") for x in changes[i:]])
            out.append(line)
    return "\n".join(out), []


def config_changes(repo: Path | str, main_sha: str, seen: Preview) -> ConfigChange:
    """The changes in `seen` (a preview against `main_sha`) that only a person may approve, as names for a card. With a
    link at a config path, in main or in the merge, any file can be the config, so every change counts. The card names
    every config file; only the list of the others is cut."""
    links = [c.path for c in seen.changes if c.new == LINK]
    for line in _read(repo, "ls-tree", "-r", "-z", main_sha)[1].split(b"\0")[:-1]:
        meta, path = line.split(b"\t", 1)
        if meta.startswith(LINK):
            links.append(path)
    config: list[Change] = []
    others: list[Change] = []
    for c in seen.changes:
        (config if _is_config(c.path) else others).append(c)
    if not any(_is_config(p) for p in links):
        others = []
    raw = b"\0".join(b" ".join((c.old, c.new, c.content, c.path)) for c in config + others)
    names, other_names = ([c.path.decode(errors="replace") for c in part] for part in (config, others))
    shown = [s for n in names for s in display_keys([n])] + display_keys(other_names)
    return ConfigChange(shown, hashlib.sha256(raw).hexdigest(), *_diff(repo, main_sha, seen.tree, config + others))


def in_the_way(repo: Path | str, main_sha: str, found: list[Change]) -> list[str]:
    """The paths on disk that main does not track and the merge would replace. Reads only, follows no link."""
    tracked: set[bytes] = set()
    submodules: set[bytes] = set()
    for line in _read(repo, "ls-tree", "-r", "-z", main_sha)[1].split(b"\0")[:-1]:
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
            if not (is_dir or p in tracked):
                return p
            if is_dir:
                todo.append(p)
    return None


class MergeRefused(GateError):
    """The merge would replace something git does not track, or a path of moshpit. Nothing was merged."""


class MoshpitPaths(MergeRefused):
    """The branch changes a path of moshpit: only the builder can fix it, in the branch."""


def check(repo: Path | str, main_sha: str, sha: str, worktree_dir: str, tid: str) -> Preview:
    """Refuse a merge that would replace something git does not track. Call it under REPO_LOCK, right before the merge
    of the same commits. It changes nothing in the checkout. Do not start a merge whose preview has a conflict: git
    writes files for it, and undoing that deletes files git does not track."""
    found = preview(repo, main_sha, sha)
    paths = moshpit_paths(found.changes, worktree_dir)
    if paths:
        raise MoshpitPaths(409, "MERGE_HYGIENE", f"task {tid}: {moshpit_paths_message(paths)}")
    paths = [] if found.conflict else in_the_way(repo, main_sha, found.changes)
    if paths:
        raise MergeRefused(409, "MERGE_BLOCKED", f"task {tid}: the project folder has files that git does not track "
                           f"where this merge writes: {', '.join(display_keys(paths))}. Nothing was merged or changed. "
                           "Move them somewhere else, then retry the merge")
    return found
