"""A copy of one commit of a repository, for a run that reads code somebody else wrote.

The copy is made from the commit's objects, never from the files on disk, and it lives in a private folder of moshpit
beside the data folder. It holds plain files only: no `.git`, no `.env` file, no link, no submodule, no name that
leaves the copy or is not plain text. Nothing is written to the repository and nothing of it runs."""

import tempfile
from dataclasses import dataclass
from pathlib import Path

from moshpit.flow.attach import is_env_file, top
from moshpit.flow.codemap import shown
from moshpit.flow.gitio import head
from moshpit.gates.errors import GateError
from moshpit.gitsafe import run_host
from moshpit.runs import scratch
from moshpit.safe_read import ReadError, write_new_under

MAX_FILE = 1_000_000  # bytes; a larger file is left out
BATCH = 32_000_000  # bytes of files that one git call hands over
PREFIX = "snap-"
_READ = ("--no-replace-objects",)  # the objects of the commit itself, not what a replace ref puts in their place


@dataclass
class Snapshot:
    path: Path
    commit: str
    left_out: list[tuple[str, str]]  # (the name, fit to be shown; why it is not in the copy)


def root(data_dir: Path | str) -> Path:
    """The folder that holds the copies: beside the data folder, which a run may not read."""
    return scratch.private_root(data_dir, "snapshots")


def _why_left_out(mode: str, path: str, size: int) -> str | None:
    parts = path.split("/")
    if not mode.startswith("100"):  # only a plain file is copied
        return {"160000": "submodule", "120000": "link"}.get(mode, "not a file")
    if any(p in ("", ".", "..") for p in parts):
        return "unsafe path"
    if any(p.lower() == ".git" for p in parts):
        return "git folder"
    if is_env_file(path.lower()):
        return "env file"
    if not path.isprintable():  # a control or direction character, or bytes that are not text
        return "odd name"
    if size > MAX_FILE:
        return "too large"
    return None


def _failed(what: str) -> GateError:
    return GateError(409, "SNAPSHOT_FAILED", f"the copy of the commit could not be made: {what}")


def _entries(repo: Path, commit: str) -> list[tuple[str, str, str, int]]:
    r = run_host(repo, "ls-tree", "-r", "-z", "-l", "--full-tree", commit, before=_READ)
    if r.returncode != 0:
        raise _failed("git could not list its files")
    out = []
    for entry in r.stdout.decode("utf-8", "surrogateescape").split("\0"):
        if entry:
            meta, _, path = entry.partition("\t")
            mode, _, sha, size = meta.split()
            out.append((mode, sha, path, int(size) if size.isdigit() else 0))
    return out


def _write(repo: Path, folder: Path, batch: list[tuple[str, str, int]]) -> None:
    """Write the files of `batch` (object id, path, size) from one `git cat-file --batch`."""
    r = run_host(repo, "cat-file", "--batch", before=_READ, input="".join(f"{sha}\n" for sha, _, _ in batch).encode())
    if r.returncode != 0:
        raise _failed("git could not read a file")
    data, at = r.stdout, 0
    for sha, path, size in batch:
        line_end = data.find(b"\n", at)
        if data[at:line_end].decode("ascii", "replace") != f"{sha} blob {size}":
            raise _failed("git answered with another object")
        *parts, name = path.split("/")
        write_new_under(folder, parts, name, data[line_end + 1:line_end + 1 + size])
        at = line_end + 1 + size + 1


def make(repo: Path | str, commit: str, data_dir: Path | str, batch_bytes: int = BATCH) -> Snapshot:
    """Copy the files of `commit`, a full commit id of the repository. GateError when it is none, or when the copy
    cannot be made; no folder is left then. `batch_bytes`: how much one git call hands over."""
    repo = top(repo)[0]
    if head(repo, f"{commit}^{{commit}}") != commit:  # git answers with the full id: a name or a short id differs
        raise GateError(409, "NOT_A_COMMIT", "the copy needs the full id of a commit of the repository")
    home = root(data_dir)
    folder = Path(tempfile.mkdtemp(prefix=PREFIX, dir=home))
    left_out: list[tuple[str, str]] = []
    try:
        batch: list[tuple[str, str, int]] = []
        held = 0
        for mode, sha, path, size in _entries(repo, commit):
            if why := _why_left_out(mode, path, size):
                left_out.append((shown(path), why))
                continue
            batch.append((sha, path, size))
            held += size
            if held > batch_bytes:
                _write(repo, folder, batch)
                batch, held = [], 0
        if batch:
            _write(repo, folder, batch)
    except (ReadError, OSError) as e:
        scratch.remove_in(home, folder, PREFIX)
        raise _failed(type(e).__name__) from None
    except BaseException:
        scratch.remove_in(home, folder, PREFIX)
        raise
    return Snapshot(folder, commit, left_out)


def is_copy(data_dir: Path | str, path: Path | str) -> bool:
    """True for a folder that `make` made for this data folder: a real folder, not a link, in the root of the copies."""
    p = Path(path)
    return (p.parent == scratch.beside(data_dir, "snapshots") and p.name.startswith(PREFIX)
            and scratch.own_dir(p) is not None)


def remove(data_dir: Path | str, path: Path | str) -> None:
    """Delete a copy. A folder that `make` did not make is left alone."""
    scratch.remove_in(scratch.beside(data_dir, "snapshots"), path, PREFIX)
