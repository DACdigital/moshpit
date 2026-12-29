"""What a merge would change in main: the check before `git merge` that it replaces no file git does not track, and the
files in it that only a person may approve (`config_changes`).

Git keeps an untracked file, but it treats an ignored one as disposable and replaces it. So moshpit works out what the
merge would write and looks for itself. Paths are bytes here: git allows any name."""

import hashlib
import os
import re
import stat
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from moshpit.flow.gitio import git_bytes
from moshpit.flow.hygiene import clean_key, display_keys
from moshpit.gates.errors import GateError
from moshpit.privacy import gives_secret_away, secret_block_lines, short_reason, unseen
from moshpit.worktree import DEFAULT_WORKTREE_DIR

SUBMODULE = b"160000"
ABSENT = b"000000"
LINK = b"120000"
DEFINITION = ".moshpit"

# A merge that changes a file in the definition folder needs a person, whatever the approval mode: these files decide what
# the agents are told and may run, and agents are told to open the folder. There are no exceptions: moshpit commits its
# own records on main, not on a task branch.
# The other names are files and folders that tools on the person's computer (an editor, a shell, a git hook or version
# manager) can run by themselves, and the settings of agent tools. moshpit's own agents load none of them
# (tests/test_cli_project_files.py).
CONFIG_NAMES = (  # in any folder
    ".vscode", ".idea", ".husky", ".devcontainer", ".devcontainer.json", ".envrc", ".pre-commit-config.yaml",
    ".lefthook", ".lefthook-local", ".mise",
    *(f"{dot}lefthook{local}.{end}" for dot in ("", ".") for local in ("", "-local")
      for end in ("yml", "yaml", "toml", "json", "jsonc")),
    "mcp.json", ".mcp.json", ".claude", ".cursor", ".codex", ".gemini", ".opencode")  # settings of agent tools
# What an exact name cannot say, in any folder: mise config files and folders, and VS Code workspace files.
CONFIG_PATTERN = re.compile(r"(^|/)(\.?mise(\.[^/]*)?\.toml|mise/(config(\.[^/]*)?\.toml|conf\.d)|\.config/mise"
                            r"|[^/]*\.code-workspace)(/|$)")
LINK_PARENTS = ("mise", ".config")  # a link with one of these names can stand for the first part of a pattern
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
    changes = _changes(repo, main_sha, tree.decode())
    if code == 0:
        return Preview(changes, tree.decode(), False, [], "")
    end = rest.index(b"")  # the files in conflict, an empty field, then the messages
    files = [f.decode(errors="replace") for f in rest[:end]]
    # A file git would move aside is listed as `name~<commit>`, which is not on disk: show the name.
    files = list(dict.fromkeys(f.split(f"~{main_sha}")[0].split(f"~{sha}")[0] for f in files))
    return Preview(changes, tree.decode(), True, files, _conflict_line(rest[end + 1:]))


def _changes(repo: Path | str, before: str, after: str) -> list[Change]:
    """The files that differ between two trees or commits."""
    _, diff = _read(repo, "diff-tree", "-r", "-z", "--raw", "--no-renames", "--ignore-submodules=none", before, after)
    fields = diff.split(b"\0")
    changes = []
    for meta, path in zip(fields[::2], fields[1::2], strict=False):  # the list ends with an empty field
        old, new, was, now = meta.lstrip(b":").split()[:4]
        changes.append(Change(path, old, new, was + b" " + now))
    return changes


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
    card shows of it, `cut` names the files it does not show in full, and `hidden` those with a line left out."""
    files: list[str]
    digest: str
    diff: str
    cut: list[str]
    hidden: list[str]

    def payload(self) -> dict:
        """What the merge gate carries; {} when there is nothing."""
        return {"config_changed": self.files, "config_digest": self.digest, "config_diff": self.diff,
                "config_cut": self.cut, "config_hidden": self.hidden} if self.files else {}


def _is_config(path: bytes) -> bool:
    """True for the definition folder, for a name in CONFIG_NAMES or CONFIG_PATTERN, and for anything inside them: a
    folder can take the place of a file."""
    name = _plain(path.decode(errors="replace"))
    parts = name.split("/")
    return parts[0] == DEFINITION or any(p in CONFIG_NAMES for p in parts) or bool(CONFIG_PATTERN.search(name))


def _leads_to_config(link: bytes) -> bool:
    """True when the config can be behind this link."""
    return _is_config(link) or _plain(link.decode(errors="replace")).split("/")[-1] in LINK_PARENTS


def _names(changes: list[Change]) -> list[str]:
    """The files for the card: every config file, but only the first ones of the others, which a link brings in."""
    config, others = ([c.path.decode(errors="replace") for c in changes if _is_config(c.path) is want]
                      for want in (True, False))
    return [s for n in config for s in display_keys([n])] + display_keys(others)


class _Side:
    """The whole file before or after the change: a hunk can start in the middle of a private key."""

    def __init__(self, repo: Path | str, mode: bytes, blob: bytes):
        there = mode not in (ABSENT, SUBMODULE)
        text = _read(repo, "cat-file", "blob", blob.decode())[1].decode(errors="backslashreplace") if there else ""
        self.lines, self.blocks = text.split("\n"), secret_block_lines(text)

    def secret(self, n: int) -> bool:
        """Whether line `n`, counted from 1, gives a secret away."""
        return n in self.blocks or gives_secret_away(self.lines[n - 1], self.lines[n - 2] if n > 1 else "")


LEFT_OUT = "[this line is not shown: it can hold a key, a password, a login or a home folder]"


def _file_diff(repo: Path | str, main_sha: str, tree: str, c: Change) -> Iterator[tuple[str, int]]:
    """(line, 0) for each line of the diff of one file, or (a mark, the length of the line that is left out).

    An agent wrote the file, so nothing is hidden without a word: a character nobody can see is shown as its code, and a
    line that gives a secret away is marked."""
    old, new = (_Side(repo, mode, blob) for mode, blob in zip((c.old, c.new), c.content.split(), strict=True))
    # An attribute of the project can call a file binary, and its .gitmodules can tell git to skip a submodule: both
    # would hide the lines.
    raw = _read(repo, "diff-tree", "-r", "-p", "-U3", "--text", "--no-renames", "--ignore-submodules=none",
                main_sha, tree, "--", os.fsdecode(c.path))[1]
    name = clean_key(c.path.decode(errors="replace"))  # whole: two long names can have the same start
    # A change of the type is two parts, one that deletes and one that adds. Any part after those is a file in a folder
    # of the same name, which has its own turn.
    parts = 2 if ABSENT not in (c.old, c.new) and c.old[:3] != c.new[:3] else 1
    a = b = 0  # the next line of each side; 0 in a header
    for line in raw.decode(errors="backslashreplace").removesuffix("\n").split("\n"):
        if line.startswith("diff "):
            if not parts:
                return
            parts, a, b = parts - 1, 0, 0
            yield f"diff --git a/{name} b/{name}", 0
        elif m := re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", line):
            a, b = int(m[1]), int(m[2])
            yield m[0], 0  # git adds a line from higher up here, which can be a part of a key
        elif not (a or b):
            if line.startswith(("--- ", "+++ ")) and line[4:] != "/dev/null":  # git puts an odd name in quotes
                line = f"{line[:4]}{'a' if line[0] == '-' else 'b'}/{name}"
            if not line.startswith("index "):  # ids for git, which can get longer
                yield line, 0
        else:
            sign = line[:1]
            too_long = len(line) > DIFF_CHARS  # it is cut, so do not search it
            secret = not too_long and ((sign in "- " and old.secret(a)) or (sign in "+ " and new.secret(b)))
            a, b = a + (sign in "- "), b + (sign in "+ ")
            yield (sign + LEFT_OUT if secret else line if too_long
                   else "".join(f"<U+{ord(ch):04X}>" if unseen(ch) else ch for ch in line)), len(line) * secret


def _diff(repo: Path | str, main_sha: str, tree: str, changes: list[Change]) -> tuple[str, list[str], list[str]]:
    """(the changed lines, the files that do not fit, the files with a line left out). Whole lines only."""
    out: list[str] = []
    hidden: list[Change] = []
    room = DIFF_CHARS
    for i, c in enumerate(changes):
        for line, left_out in _file_diff(repo, main_sha, tree, c):
            room -= max(len(line), left_out) + 1  # the search for secrets took the whole line
            if room < 0 or len(out) == DIFF_LINES:
                return "\n".join(out), _names(changes[i:]), _names(hidden)
            out.append(line)
            if left_out and c not in hidden:
                hidden.append(c)
    return "\n".join(out), [], _names(hidden)


def config_changes(repo: Path | str, main_sha: str, seen: Preview, approved: frozenset[bytes] = frozenset()) -> ConfigChange:
    """The changes in `seen` (a preview against `main_sha`) that only a person may approve, as names for a card. With a
    link at a config path, in main or in the merge, any file can be the config, so every change counts; an approved link
    is still a link. The card names every config file; only the list of the others is cut."""
    links = [c.path for c in seen.changes if c.new == LINK]
    for line in _read(repo, "ls-tree", "-r", "-z", main_sha)[1].split(b"\0")[:-1]:
        meta, path = line.split(b"\t", 1)
        if meta.startswith(LINK):
            links.append(path)
    config: list[Change] = []
    others: list[Change] = []
    for c in seen.changes:
        (config if _is_config(c.path) else others).append(c)
    if not any(_leads_to_config(p) for p in links):
        others = []
    config, others = ([c for c in found if c.path not in approved] for found in (config, others))
    raw = b"\0".join(b" ".join((c.old, c.new, c.content, c.path)) for c in config + others)
    return ConfigChange(_names(config + others), hashlib.sha256(raw).hexdigest(), *_diff(repo, main_sha, seen.tree, config + others))


def since_review(repo: Path | str, main_sha: str, reviewed: str | None, head: str) -> dict:
    """What the merge gate carries about the changes between the reviewed commit and `head`; {} when there are none. The
    reviewed commit is first merged, in memory, with what the branch has of main: main's own changes are not in it, and a
    conflict that was solved by hand is. What cannot be compared is said, never taken as no change."""
    if reviewed == head:
        return {}
    try:
        if not reviewed:
            raise GateError(409, "MERGE_CHECK_ERROR", "the reviewed commit is not stored")
        base = _read(repo, "merge-base", main_sha, head)[1].decode().strip()
        merged = preview(repo, base, reviewed)
        before = merged.tree
        changes = _changes(repo, before, head)
        diff, cut, hidden = _diff(repo, before, head, changes)
    except GateError:
        return {"since_review": {"unknown": True, "reviewed": reviewed}}
    if not changes and not merged.conflict:
        return {}
    solved = display_keys(merged.files) if merged.conflict else []
    # git can leave one side of a conflict in place, without marks: whoever took that side has decided it all the same
    return {"since_review": {"files": list(dict.fromkeys(_names(changes) + solved)), "diff": diff, "cut": cut,
                             "hidden": hidden, "solved": solved, "reviewed": reviewed}}


def same_in(repo: Path | str, commit: str, changes: list[Change]) -> list[Change]:
    """Those of `changes` whose new content the commit has too: the same bytes and mode, or no such file in both."""
    there = {}
    for line in _read(repo, "ls-tree", "-r", "-z", commit)[1].split(b"\0")[:-1]:
        meta, path = line.split(b"\t", 1)
        mode, _, blob = meta.split()
        there[path] = (mode, blob)
    return [c for c in changes if (c.path not in there if c.new == ABSENT
                                   else there.get(c.path) == (c.new, c.content.split()[1]))]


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
