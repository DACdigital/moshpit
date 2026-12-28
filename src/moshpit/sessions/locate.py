"""Where the session files of a repo live: the encoded store folder of the repo, its worktrees and task folders."""

import json
import os
import re
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from moshpit import gitsafe
from moshpit.gates.errors import GateError
from moshpit.safe_read import ReadError, open_safe, plain_files_under, read_text_safe
from moshpit.sessions import SESSION_MAX_BYTES

HEAD_BYTES = 64 * 1024  # the front of a session file the metadata is read from
TAIL_BYTES = 256 * 1024  # the back of a session file the metadata is read from
LIVE_SECONDS = 120  # a session whose file changed within this many seconds of `now` is live
TITLE_MAX_CHARS = 120


@dataclass(frozen=True)
class SessionInfo:
    """One session file as the listing sees it: identity and metadata, never the conversation itself."""

    id: str  # the file stem, a UUID
    title: str | None
    started: str | None  # the first `timestamp` seen, a string or None
    ended: str | None  # the last `timestamp` seen; None sorts last
    branch: str | None  # the last `gitBranch` seen
    cwd_rel: str  # "<repo>" or "<worktree:NAME>", never an absolute path
    bytes: int  # the size of the file
    live: bool  # the file mtime is within LIVE_SECONDS of `now`


def encode_cwd(path: str) -> str:
    """The store folder name of an absolute path: every character outside [A-Za-z0-9] replaced by `-`."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def _resolved(path: Path) -> Path:
    """`path.resolve()`, or `path` itself when it cannot resolve: a symlink loop raises `RuntimeError` naming
    the path, and one unresolvable path must not kill the whole listing."""
    try:
        return path.resolve()
    except RuntimeError:  # a symlink loop; resolve() in non-strict mode swallows every OSError, so none escapes
        return path


def repo_cwds(repo: Path, task_folders: Sequence[str] = ()) -> list[str]:
    """The repo path, every worktree path git lists for it that is one of this repo (`_is_worktree`), then
    `task_folders` (a folder with its own `.git` is not a worktree, so the caller takes them from the task table): repo
    first, no duplicates. Duplicates are decided by resolved path, so a symlinked repo path is not listed again as its
    real worktree."""
    cwds = [str(repo)]
    seen = {_resolved(repo)}
    for p in (*(p for p in _worktree_paths(repo) if _is_worktree(repo, Path(p))), *task_folders):
        real = _resolved(Path(p))
        if real not in seen:
            seen.add(real)
            cwds.append(p)
    return cwds


def _is_worktree(repo: Path, folder: Path) -> bool:
    """The list of `git worktree list` is a record inside the repo, which can be written by hand or be out of date, so
    the folder has to say the same: its `.git` is a plain file that names a folder directly under
    `<repo>/.git/worktrees`. A removed folder counts only inside the repo, where no other project can be."""
    root = _resolved(repo)
    if not os.path.lexists(folder):
        return _resolved(folder).is_relative_to(root)
    try:
        said = read_text_safe(folder / ".git", max_bytes=HEAD_BYTES)
    except ReadError:  # none, a folder, a link or unreadable
        return False
    named = said.strip().removeprefix("gitdir: ")
    try:
        return said.startswith("gitdir: ") and _resolved(folder / named).parent == root / ".git" / "worktrees"
    except ValueError:  # a NUL: no such folder can exist
        return False


def _worktree_paths(repo: Path) -> list[str]:
    """The paths `git worktree list` gives; a git failure (not a repo, no git) gives none."""
    try:
        r = gitsafe.run(repo, "worktree", "list", "--porcelain", "-z")
    except (ValueError, OSError, RuntimeError, GateError):
        # RuntimeError: resolve() of a symlink-loop repo path raises inside gitsafe, naming the path; it is
        # not ours to catch there, so a loop counts as a git failure here and no path-carrying error escapes
        return []
    if r.returncode != 0:
        return []
    # `-z` NUL-terminates fields: paths keep spaces and newlines
    return [f[len("worktree "):] for f in r.stdout.split("\0") if f.startswith("worktree ")]


def list_sessions(repo: Path, store: Path | None = None, now: float | None = None,
                  task_folders: Sequence[str] = ()) -> list[SessionInfo]:
    """The session files of `repo`, its worktrees and `task_folders` under the store (default: the user's Claude projects
    dir), newest `ended` first and files without an `ended` last, newest file mtime first among themselves.
    A missing store or folder is an empty list, not an error. `now` is the clock `live` is measured against
    (default: the real time)."""
    base = Path.home() / ".claude" / "projects" if store is None else store
    when = time.time() if now is None else now
    out: list[tuple[SessionInfo, float]] = []  # (record, mtime): the mtime orders records with an unknown ended
    seen: set[str] = set()
    entries = [(cwd, "<repo>" if i == 0 else f"<worktree:{Path(cwd).name}>")
               for i, cwd in enumerate(repo_cwds(repo, task_folders))]
    # a symlinked repo: repo_cwds dedupe drops its real path, so scan both folders, each once
    real = _resolved(repo)
    entries.append((str(real), "<repo>"))  # a plain repo repeats it here; the folder dedupe below lists it once
    for cwd, rel in entries:
        folder = encode_cwd(cwd)
        if folder in seen:
            continue  # the encoding is lossy: two cwds can name one folder, its files are listed once
        seen.add(folder)
        try:
            names = plain_files_under(base, [folder])
        except ReadError:
            continue  # no store, no folder, a link or an unreadable folder: nothing to list
        for name in names:
            if name.endswith(".jsonl"):
                found = _session_info(base / folder / name, rel, when)
                if found is not None:
                    out.append(found)
    out.sort(key=lambda item: item[1], reverse=True)  # newest mtime first
    # stable: newest ended first; the ties — all the unknown ended ones — keep the mtime order from above
    out.sort(key=lambda item: item[0].ended or "", reverse=True)
    return [info for info, _ in out]


def session_files(repo: Path, store: Path, sid: str) -> list[Path]:
    """The files of one listed session id under the store folders of `repo` and its worktrees."""
    found = []
    for folder in dict.fromkeys(encode_cwd(cwd) for cwd in (*repo_cwds(repo), str(_resolved(repo)))):
        try:
            if f"{sid}.jsonl" in plain_files_under(store, [folder]):
                found.append(store / folder / f"{sid}.jsonl")
        except ReadError:
            continue
    return found


def _session_info(path: Path, rel: str, when: float) -> tuple[SessionInfo, float] | None:
    """One session file as (SessionInfo, its mtime), or None when it is skipped: a stem that is not a UUID,
    or a file `open_safe` refuses (a link, not regular, over the cap, gone since the listing)."""
    try:
        uuid.UUID(path.stem)
    except ValueError:
        return None
    try:
        with open_safe(path, max_bytes=SESSION_MAX_BYTES) as f:
            fd = f.fileno()
            st = os.fstat(fd)
            size = st.st_size
            # The reader from open_safe is not seekable, so the bounded read goes to the checked descriptor:
            # os.read for the head, os.pread for the tail (pread leaves the descriptor offset alone). Both
            # together are at most HEAD_BYTES + TAIL_BYTES; the cap itself was checked at the open.
            tail_start = max(0, size - TAIL_BYTES)
            head = os.read(fd, min(size, HEAD_BYTES))
            tail = b"" if size <= HEAD_BYTES else os.pread(fd, TAIL_BYTES, tail_start)
    except (ReadError, OSError):
        return None
    started, ended, branch, title = _metadata(head, tail, tail_start > 0)
    return (SessionInfo(id=path.stem, title=title, started=started, ended=ended, branch=branch, cwd_rel=rel,
                        bytes=size, live=abs(st.st_mtime - when) <= LIVE_SECONDS), st.st_mtime)


def _metadata(head: bytes, tail: bytes, drop_tail_first: bool) -> tuple[str | None, str | None, str | None,
                                                                        str | None]:
    """(started, ended, branch, title) from the complete lines of the two chunks: `timestamp` first seen is
    started and last seen is ended, branch is the last `gitBranch`, title the last string `customTitle` of a
    `custom-title` object, else the last string `aiTitle` of an `ai-title` object; branch and title are cut to
    TITLE_MAX_CHARS. Other lines are skipped: invalid JSON, invalid UTF-8, not an
    object, nested too deep to parse. `drop_tail_first` drops the first line of a tail chunk that starts
    mid-file (a partial line). When the tail window holds no complete line (the file's last line is longer
    than TAIL_BYTES), the last-seen values stay None rather than the stale head values."""
    started: str | None = None
    ended: str | None = None
    branch: str | None = None
    title: str | None = None
    ai_title: str | None = None
    head_lines = _complete_lines(head, False)
    tail_lines = _complete_lines(tail, drop_tail_first)
    for lines in (head_lines, tail_lines):
        for line in lines:
            try:
                obj = json.loads(line)
            except (ValueError, RecursionError):  # invalid JSON, invalid UTF-8 (one of ValueError), too deep
                continue
            if not isinstance(obj, dict):
                continue
            ts = obj.get("timestamp")
            if isinstance(ts, str):
                started = started if started is not None else ts
                ended = ts
            gb = obj.get("gitBranch")
            if isinstance(gb, str):
                branch = gb
            if obj.get("type") == "custom-title" and isinstance(obj.get("customTitle"), str):
                title = obj["customTitle"]
            if obj.get("type") == "ai-title" and isinstance(obj.get("aiTitle"), str):
                ai_title = obj["aiTitle"]
    if tail and drop_tail_first and not tail_lines:
        # the file's last line is longer than the whole tail window: the last-seen values are unknown,
        # head values would be stale
        ended = None
        branch = None
        title = ai_title = None
    return (started, ended, None if branch is None else branch[:TITLE_MAX_CHARS],
            (title or ai_title or "")[:TITLE_MAX_CHARS] or None)


def _complete_lines(chunk: bytes, drop_first: bool) -> list[bytes]:
    """The complete lines of a chunk: an unterminated last line is dropped (partial), and with `drop_first`
    the first line too (a chunk that starts mid-file has a partial first line)."""
    lines = chunk.split(b"\n")[:-1]
    return lines[1:] if drop_first and lines else lines