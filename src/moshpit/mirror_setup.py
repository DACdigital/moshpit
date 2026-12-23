"""The bootstrap of a project's mirror (`moshpit mirror setup`) and the confirmation of its main by a person.

The clone's main is only a claim. It becomes the mirror's main without a person only when nothing local would be lost
or trusted by that: the forge's main has it, and then the mirror takes the forge's. Otherwise it waits in the holding
ref until a person confirms that exact sha. The forge is asked first: when it cannot be reached nothing is held, so
there is nothing to confirm around the check. Running setup again is safe.

Each change of the mirror has an audit row, written after the mirror's locks are released: no DB lock is held while git
runs. A refusal is a `MirrorUnavailable` with a fixed category and text. Who may
call this (a person at the command line) is the caller's rule.
"""

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from moshpit import audit, gitsafe, mirror, mirror_import, mirror_remote

HOLDING = mirror_import.HOLDING

_NONE = "0" * 40  # the old value of a ref that must not exist yet


@dataclass(frozen=True)
class Outcome:
    state: str  # ready (nothing to do) | set (main is the forge's) | pending (a person has to confirm `sha`)
    sha: str
    ahead: tuple[tuple[str, str], ...] = ()  # (sha, subject) the forge lacks, newest first, at most 50
    total: int = 0


def _value(m: Path, ref: str) -> str:
    return gitsafe.run_mirror(m, "rev-parse", "--verify", "--quiet", refs=[ref]).stdout.strip()


def _ancestor(m: Path, old: str, new: str) -> bool:
    return gitsafe.run_mirror(m, "merge-base", "--is-ancestor", old, new).returncode == 0


def _drop_holding(m: Path, main: str) -> None:
    """Remove a holding ref that `main` already contains: what a stop between the two ref writes leaves."""
    held = _value(m, HOLDING)
    if held and _ancestor(m, held, main):
        gitsafe.run_mirror(m, "update-ref", "-d", HOLDING)


def _record(conn: sqlite3.Connection, pid: str, action: str, detail: dict) -> None:
    audit.record(conn, pid, action, "project", pid, detail)
    conn.commit()


def _set_main(m: Path, main_branch: str, sha: str) -> None:
    if gitsafe.run_mirror(m, "update-ref", f"refs/heads/{main_branch}", sha, _NONE).returncode != 0:
        raise mirror.MirrorUnavailable("git_failed")


def _ahead(m: Path, sha: str, base: str | None) -> tuple[tuple[tuple[str, str], ...], int]:
    """The commits `sha` has that `base` lacks (all of them with no base): the newest 50, and the full count."""
    without = [f"^{base}"] if base else []
    log = gitsafe.run_mirror(m, "log", "--format=%H %s", "--max-count=50", *without, refs=[sha])
    count = gitsafe.run_mirror(m, "rev-list", "--count", sha, *without)
    if log.returncode != 0 or count.returncode != 0:
        raise mirror.MirrorUnavailable("git_failed")
    rows = tuple((line[:40], line[41:]) for line in log.stdout.split("\n") if line)  # "\n" only: a subject may hold
    return rows, int(count.stdout)                                                   # other line breaks


@mirror.refusals()
def setup(conn: sqlite3.Connection, data_dir: Path | str, pid: str, main_branch: str, *, repo_path: Path | str,
          remote: str | None, key: Path | str | None) -> Outcome:
    """Make the mirror and give it its main, or leave it pending. `remote` and `key` are the project's push.remote and
    push.key; with no remote there is no forge and a person always confirms."""
    path = mirror.mirror_path(data_dir, pid)
    if os.path.lexists(path):
        with mirror.opened(data_dir, pid, main_branch) as m:
            main = _value(m, f"refs/heads/{main_branch}")
            if main:
                mirror_import.drop_leftovers(m, main_branch)
                _drop_holding(m, main)
                return Outcome("ready", main)
    if remote:
        mirror_remote.check_access(data_dir, pid, key or "")  # before anything is made
    if not os.path.lexists(path):
        mirror.create(data_dir, pid, main_branch, repo_path=repo_path)
        _record(conn, pid, "mirror create", {})
    forge = mirror_remote.fetch_main(data_dir, pid, main_branch, remote=remote, key=key or "") if remote else None
    with mirror.opened(data_dir, pid, main_branch) as m:
        held = _value(m, HOLDING)
    try:
        sha = mirror_import.import_main(data_dir, pid, main_branch, repo_path=repo_path)
    except mirror_import.ImportRefused as e:
        if e.category == "too_large":
            _record(conn, pid, "mirror import", {"refused": e.category})
        raise
    if not held:
        _record(conn, pid, "mirror import", {"sha": sha})
    with mirror.opened(data_dir, pid, main_branch) as m:
        mirror_import.drop_leftovers(m, main_branch)  # a crash while main was written leaves its lock
        taken = forge if forge and _ancestor(m, sha, forge) else None
        if taken:
            _set_main(m, main_branch, taken)
            _drop_holding(m, taken)
        else:
            rows, total = _ahead(m, sha, forge)
    if taken:
        _record(conn, pid, "mirror fetch", {"sha": taken})
        return Outcome("set", taken)
    return Outcome("pending", sha, rows, total)


@mirror.refusals()
def confirm_main(conn: sqlite3.Connection, data_dir: Path | str, pid: str, main_branch: str, sha: str) -> None:
    """A person takes `sha`, the one that waits, as the mirror's main. Confirming a set main again does nothing; a set
    main is never replaced."""
    try:
        with mirror.opened(data_dir, pid, main_branch) as m:
            mirror_import.drop_leftovers(m, main_branch)
            main = _value(m, f"refs/heads/{main_branch}")
            if main:
                if main != sha:
                    raise mirror.MirrorUnavailable("main_set")
                _drop_holding(m, main)
                return
            held = _value(m, HOLDING)
            if held != sha:
                raise mirror.MirrorUnavailable("sha_mismatch" if held else "not_waiting")
            _set_main(m, main_branch, sha)
            _drop_holding(m, sha)
        _record(conn, pid, "mirror confirm", {"sha": sha})
    except mirror.MirrorUnavailable as e:
        if e.category == "missing":
            raise mirror.MirrorUnavailable("not_waiting") from None
        raise
