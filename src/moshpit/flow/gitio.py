"""Small git helpers for the flow: commit given paths to the project repo, no push."""

import logging
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from moshpit.gates.errors import GateError
from moshpit.gitsafe import check_add, host_env, run_host
from moshpit.privacy import DIFF_LIKE, PLAIN_DIFF, agent_text, cut_file_quotes, git_identity_args, safe_text, scrub_paths
from moshpit.safe_read import FileMissing, NotARegularFile, ReadError, read_bytes_under, unlink_under, write_bytes_under


log = logging.getLogger(__name__)

# Writes to the project repo (commits, merges) take turns: two git processes on one index would fail.
REPO_LOCK = threading.RLock()


def _plain(args: tuple[str, ...]) -> tuple[str, ...]:
    """A diff-like subcommand with PLAIN_DIFF, also for `--quiet`: `diff.trustExitCode` starts the program there too."""
    if args[0] in ("status", "diff"):  # no second git in a submodule; `add`, `commit` and `merge` have no such option
        args = (args[0], "--ignore-submodules=dirty", *args[1:])
    return (args[0], *PLAIN_DIFF, *args[1:]) if args[0] in DIFF_LIKE else args


def _command(args: tuple[str, ...]) -> str:
    """The git command of `args`, for an error text: the first word after any `-c key=value` settings."""
    while args[0] == "-c":
        args = args[2:]
    return args[0]


def git(repo: Path | str, *args: str, check: bool = True, timeout: float | None = None) -> subprocess.CompletedProcess:
    try:
        r = run_host(repo, *_plain(args), text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise GateError(409, "GIT_FAILED", f"git {_command(args)} timed out") from None
    if check and r.returncode != 0:
        raise GateError(409, "GIT_FAILED", f"git {_command(args)} failed: {(r.stderr or r.stdout).strip()}")
    return r


def git_bytes(repo: Path | str, *args: str) -> subprocess.CompletedProcess[bytes]:
    """`git` with the output as bytes, for `-z` lists: a file name need not be UTF-8. The caller checks returncode."""
    return run_host(repo, *_plain(args))


def head(repo: Path | str, ref: str = "HEAD") -> str | None:
    r = git(repo, "rev-parse", "--verify", ref, check=False)
    return r.stdout.strip() if r.returncode == 0 else None


def branch_sha(repo: Path | str, branch: str, *, timeout: float | None = None) -> str:
    """The commit a local branch points at, as a full id. A bare name is never handed to git for a gate decision: git
    resolves `main` to refs/tags/main before refs/heads/main, and an agent can create a tag. `show-ref --verify`
    reads exactly `refs/heads/<name>`: the branch or an error. `rev-parse` would also try the tag
    refs/tags/refs/heads/<name> when the branch is gone."""
    if not branch or branch.startswith("-"):
        raise GateError(409, "GIT_FAILED", f"'{branch[:60]}' is not a branch name")
    sha = git(repo, "show-ref", "--verify", "--hash", f"refs/heads/{branch}", timeout=timeout).stdout.strip()
    # A ref can hold a tag or a tree id: only a commit id is a branch head.
    if git(repo, "rev-parse", "--verify", f"{sha}^{{commit}}", check=False, timeout=timeout).stdout.strip() != sha:
        raise GateError(409, "GIT_FAILED", f"'{branch[:60]}' does not point at a commit")
    return sha


def identity_args(repo: Path | str) -> list[str]:
    """Always commit as the repo's own neutral identity, never the global git user."""
    def local(key: str) -> str:
        return git(repo, "config", "--local", "--get", key, check=False).stdout.strip()
    return git_identity_args(local("user.name"), local("user.email"))


def commit_paths(repo: Path | str, paths: list[str], message: str, *, force: bool = False) -> str | None:
    """Stage and commit only `paths` (relative to the repo). Returns the commit id, or None if nothing changed.
    `host_env` makes every path literal: a name with a glob character in it (`a*`) is that one file.
    `force` also stages a path the project's .gitignore covers: for a file the human chose to add."""
    with REPO_LOCK:
        try:
            check_add(repo, host_env(repo), paths)
            git(repo, "add", *(["-f"] if force else []), "--", *paths)
            if git(repo, "diff", "--cached", "--quiet", "--", *paths, check=False).returncode == 0:
                return None
            git(repo, *identity_args(repo), "commit", "-q", "-m", scrub_paths(message), "--", *paths)
            return head(repo)
        except Exception:
            git(repo, "reset", "-q", "--", *paths, check=False)  # a failed commit leaves nothing staged
            raise


def clean_error(e: Exception, repo: Path | str) -> str:
    """A short reason for a reply or a log line: the exception type and strerror for an OS error, the first part of a
    git error (git's stderr holds paths), the message of a GateError or a RunError. Never an absolute path."""
    message, code = getattr(e, "message", None), getattr(e, "code", None)
    if isinstance(message, str) and isinstance(code, str):
        if code == "GIT_FAILED":
            msg = message.split(": ", 1)[0]
        else:  # a failed worktree carries what git or the setup command printed
            msg = agent_text(message) if code == "WORKTREE_FAILED" else message
    elif isinstance(e, OSError):
        msg = f"{type(e).__name__}: {e.strerror or 'failed'}"
    else:
        msg = type(e).__name__
    return safe_text(cut_file_quotes(msg).replace(str(repo), "<repo>"))


class FileKept(Exception):
    """A write failed and `restore_file` kept the new bytes on disk (git cannot say whether it committed them). `cause`
    is the first error. The file is not committed: the next write of it must commit it."""

    def __init__(self, cause: Exception):
        super().__init__(str(cause))
        self.cause = cause


def _split(rel: str) -> tuple[tuple[str, ...], str]:
    """`a/b/c` as the folder parts below the repo and the file name, for the `*_under` helpers."""
    *parts, name = rel.split("/")
    return tuple(parts), name


def snapshot(repo: Path | str, rel: str) -> bytes | None:
    """The bytes of a repo file now, or None when it (or a folder above it) does not exist. Take it before a write that
    may have to be undone. Read through the folder descriptors: a link anywhere below the repo, or in place of the
    file, raises ReadError and is never read through, nor is a folder, a FIFO or a device at the name."""
    parts, name = _split(rel)
    try:
        return read_bytes_under(repo, parts, name)
    except FileMissing:
        return None


class GitReadError(Exception):
    """git could not say what HEAD holds (a broken object, no repo, git not found). That is not "the file is not in HEAD"."""


def _unborn(repo: Path | str, run) -> bool:
    """True only for a branch with no commit yet: HEAD names refs/heads/<name> and that ref does not exist at all
    (no file, no entry, nothing broken). A garbage ref, a ref to a missing object, a detached or garbage HEAD, or
    a symbolic HEAD outside refs/heads is a failure, not an empty history."""
    s = run("symbolic-ref", "-q", "HEAD")
    ref = s.stdout.decode(errors="replace").strip()
    if s.returncode != 0 or s.stderr or not ref.startswith("refs/heads/"):
        return False
    r = run("rev-parse", "--verify", "-q", ref)  # a broken ref makes git warn on stderr; a missing one is silent
    if r.returncode != 1 or r.stderr:
        return False
    p = run("rev-parse", "--git-path", ref)
    return p.returncode == 0 and not (Path(repo) / p.stdout.decode(errors="replace").strip()).exists()


def head_blob(repo: Path | str, rel: str) -> bytes | None:
    """The bytes of `rel` in HEAD, or None when HEAD has no such file (or no commit yet).
    Raises GitReadError when git itself fails: the answer is then unknown."""
    def run(*args: str) -> subprocess.CompletedProcess:
        try:
            return run_host(repo, *args)
        except OSError as e:
            raise GitReadError(type(e).__name__) from None

    h = run("rev-parse", "--verify", "-q", "HEAD")
    if h.returncode != 0:
        if _unborn(repo, run):  # no commit yet on this branch
            # The index may still hold a file committed on another branch: then it is not "nothing committed".
            # Exit 1 means the index does not hold it; any other result means git cannot say.
            if run("ls-files", "--error-unmatch", "--", rel).returncode != 1:
                raise GitReadError("the index holds the file on an unborn branch")
            return None
        raise GitReadError("git rev-parse failed")
    t = run("ls-tree", "-z", "HEAD", "--", rel)
    if t.returncode != 0:
        raise GitReadError("git ls-tree failed")
    if not t.stdout:
        return None
    b = run("cat-file", "blob", f"HEAD:{rel}")
    if b.returncode != 0:
        raise GitReadError("git cat-file failed")
    return b.stdout


def blob_at(repo: Path | str, commit: str, rel: str) -> bytes | None:
    """The bytes of `rel` in `commit`, or None when git cannot give them."""
    try:
        b = run_host(repo, "cat-file", "blob", f"{commit}:{rel}")
    except (OSError, subprocess.SubprocessError, GateError):
        return None
    return b.stdout if b.returncode == 0 else None


def restore_file(repo: Path | str, rel: str, old: bytes | None) -> bool:
    """Put a file back to the bytes `snapshot` took (or remove it when there were none) and unstage it, so a failed
    write and commit leaves `git status` clean. `old` is what the file held before the write.

    A file git has committed is never touched: when the file differs from `old` and HEAD holds it as it is, the
    commit worked, and a step after it failed. When git cannot say what HEAD holds, the file is kept as well. Returns
    False then (the file is kept), True when the file is as it was. Never raises: the caller is already reporting the first error.
    No link below the repo is followed: a link at the name or in a folder above it makes the read fail (the file is
    kept), and the write-back and the removal go through the folder descriptors (`write_bytes_under`, `unlink_under`)."""
    parts, name = _split(rel)
    try:
        with REPO_LOCK:
            try:
                now = snapshot(repo, rel)
            except Exception:  # cannot say what the file holds: keep it, never guess
                log.exception("could not read %s; the file is kept", rel)
                return False
            if now != old:
                try:
                    in_head = head_blob(repo, rel)
                except GitReadError:  # git cannot say whether it committed: keep the file, never guess
                    log.exception("could not read %s in HEAD; the file is kept", rel)
                    return False
                if in_head == now:  # HEAD holds what was written: the commit worked
                    return False
                try:
                    if old is None:
                        unlink_under(repo, parts, name)
                    else:
                        write_bytes_under(repo, parts, name, old)
                except (ReadError, OSError):  # a link came in since the read, or the disk refused: not put back
                    log.exception("could not put %s back; the file is kept", rel)
                    return False
            git(repo, "reset", "-q", "--", rel, check=False)
            return True
    except Exception:
        log.exception("could not put %s back", rel)
        return True


@contextmanager
def restoring(repo: Path | str, rels: list[str]) -> Iterator[dict[str, bytes]]:
    """Write several repo files and commit them as one step under the repo lock. The block notes in the yielded dict
    what it wrote. When it fails before its commit, a file that still holds that comes back as it was; one that somebody
    changed since, or that cannot be read or put back, is logged by name. The first error stays the one raised.
    A caller takes the database write lock before this, never inside the block (lock order)."""
    with REPO_LOCK:
        start = head(repo)
        old: dict[str, bytes | None] = {}
        wrote: dict[str, bytes] = {}
        for rel in rels:
            try:
                old[rel] = snapshot(repo, rel)
            except NotARegularFile:  # a link at the name: the write replaces it, and a link is never put back
                old[rel] = None
            except ReadError:  # no permission, or a linked folder above it (then the write refuses in its own words)
                log.error("could not read %s; it cannot be put back after a failure", rel)
        try:
            yield wrote
        except Exception:
            for rel in old.keys() & wrote.keys():
                try:
                    now, before = snapshot(repo, rel), old[rel]
                    if now != wrote[rel]:
                        log.error("%s changed since it was written; it is left as it is", rel)
                    elif head(repo) == start or head_blob(repo, rel) != now:  # else the commit worked
                        parts, name = _split(rel)
                        if before is None:
                            unlink_under(repo, parts, name)
                        else:
                            write_bytes_under(repo, parts, name, before)
                except Exception:
                    log.exception("could not put %s back", rel)
            raise
