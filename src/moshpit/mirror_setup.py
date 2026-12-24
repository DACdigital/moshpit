"""The bootstrap of a project's mirror (`moshpit mirror setup`) and the confirmation of its main by a person.

The clone's main is only a claim. It becomes the mirror's main without a person only when nothing local would be lost
or trusted by that: the forge's main has it, and then the mirror takes the forge's. Otherwise it waits in the holding
ref until a person confirms that exact sha. The forge is asked first: when it cannot be reached nothing is held, so
there is nothing to confirm around the check. Running setup again is safe: while there is no main it drops the held
commit and takes the clone's main of now, so a person can refuse a commit by changing the clone. A mirror that has a
main only gets the forge's main fetched: its own main does not move. A fetch does not harm a
push of the project, but the push may wait for it: the fetch holds the mirror lock.

Each change of the mirror has an audit row, written with the mirror's locks released (spec 4.8). The holding ref is
dropped only after the row of the new main is written, so a later run can write a row that failed. A
refusal is a `MirrorUnavailable` with a fixed category and text. Who may call this (a person at the command line) is
the caller's rule.
"""

import json
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from moshpit import audit, gitsafe, mirror, mirror_import, mirror_remote

HOLDING = mirror_import.HOLDING
COMPARED = mirror_import.COMPARED  # the forge's main as the last setup without a main read it

_NONE = "0" * 40  # the old value of a ref that must not exist yet


@dataclass(frozen=True)
class Outcome:
    state: str  # ready (nothing to do) | set (main is the forge's) | pending (a person has to confirm `sha`)
    sha: str
    ahead: tuple[tuple[str, str], ...] = ()  # (sha, subject) the forge lacks, newest first, at most 50
    total: int = 0
    unfetched: str = ""  # ready only: the category of the failure to read the forge's main


def _value(m: Path, ref: str) -> str:
    return gitsafe.run_mirror(m, "rev-parse", "--verify", "--quiet", refs=[ref]).stdout.strip()


def _ancestor(m: Path, old: str, new: str) -> bool:
    return gitsafe.run_mirror(m, "merge-base", "--is-ancestor", old, new).returncode == 0


def _record(conn: sqlite3.Connection, pid: str, action: str, detail: dict, failed: str = "not_recorded") -> None:
    try:
        audit.record(conn, pid, action, "project", pid, detail)
        conn.commit()
    except sqlite3.Error:
        conn.rollback()
        raise mirror.MirrorUnavailable(failed) from None


def _recorded(conn: sqlite3.Connection, pid: str, action: str, key: str = "", value: str = "") -> bool:
    """Is there a row of `action` for the project (with `value` under `key` in its detail, when a key is given)?"""
    rows = conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND action = ?", (pid, action))
    return any(not key or json.loads(r[0]).get(key) == value for r in rows.fetchall())


def _drop_holding(data_dir: Path | str, pid: str, main_branch: str) -> None:
    """Only with main set: no import writes the holding ref then, so it is still the one whose row is written."""
    with mirror.opened(data_dir, pid, main_branch) as m:
        mirror_import.drop_leftovers(m, main_branch)
        gitsafe.run_mirror(m, "update-ref", "-d", HOLDING)


def _settle(conn: sqlite3.Connection, data_dir: Path | str, pid: str, main_branch: str) -> str:
    """The mirror's main, or "". With main set, a holding ref it contains is what a failed audit write or a stop left:
    write the row of that step if it is missing, then drop the ref."""
    with mirror.opened(data_dir, pid, main_branch) as m:
        main = _value(m, f"refs/heads/{main_branch}")
        if not main:
            return ""
        mirror_import.drop_leftovers(m, main_branch)
        held = _value(m, HOLDING)
        if not held or not _ancestor(m, held, main):
            return main
        seen = _value(m, COMPARED)
    if seen == main:  # setup took the forge's main
        if not _recorded(conn, pid, "mirror fetch", "main", main):
            _record(conn, pid, "mirror fetch", {"main": main, "old": None}, "main_not_recorded")
    elif held == main and not _recorded(conn, pid, "mirror confirm", "sha", main):  # a person confirmed it
        _record(conn, pid, "mirror confirm", {"sha": main, "forge_sha": seen or None}, "main_not_recorded")
    _drop_holding(data_dir, pid, main_branch)
    return main


def _set_main(m: Path, main_branch: str, sha: str) -> None:
    if gitsafe.run_mirror(m, "update-ref", f"refs/heads/{main_branch}", sha, _NONE).returncode != 0:
        raise mirror.MirrorUnavailable("git_failed")


def _ahead(m: Path, sha: str, base: str | None) -> tuple[tuple[tuple[str, str], ...], int]:
    """The commits `sha` has that `base` lacks (all of them with no base): the newest 50, and the full count."""
    log = gitsafe.run_mirror(m, "log", "--format=%H %s", "--max-count=50", refs=[f"{base}..{sha}" if base else sha])
    count = gitsafe.run_mirror(m, "rev-list", "--count", sha, *([f"^{base}"] if base else []))
    if log.returncode != 0 or count.returncode != 0:
        raise mirror.MirrorUnavailable("git_failed")
    rows = tuple((line[:40], line[41:]) for line in log.stdout.split("\n") if line)  # "\n" only: a subject may hold
    return rows, int(count.stdout)                                                   # other line breaks


def _refresh(data_dir: Path | str, pid: str, main_branch: str, remote: str, key: Path | str | None) -> str:
    """Fetch the forge's main into a set-up mirror. "" or the category of why it could not."""
    try:
        mirror_remote.fetch_main(data_dir, pid, main_branch, remote=remote, key=key or "")
    except mirror_remote.RemoteUnavailable as e:
        return e.category
    return ""


@mirror.refusals()
def setup(conn: sqlite3.Connection, data_dir: Path | str, pid: str, main_branch: str, *, repo_path: Path | str,
          remote: str | None, key: Path | str | None) -> Outcome:
    """Make the mirror and give it its main, or leave it pending. `remote` and `key` are the project's push.remote and
    push.key; with no remote there is no forge and a person always confirms."""
    path = mirror.mirror_path(data_dir, pid)
    ready = _settle(conn, data_dir, pid, main_branch) if os.path.lexists(path) else ""
    if ready:
        return Outcome("ready", ready, unfetched=_refresh(data_dir, pid, main_branch, remote, key) if remote else "")
    if remote:
        mirror_remote.check_access(data_dir, pid, key or "")  # before anything is made
    made = not os.path.lexists(path)
    if made:
        mirror.create(data_dir, pid, main_branch, repo_path=repo_path)
    if made or not _recorded(conn, pid, "mirror create"):
        _record(conn, pid, "mirror create", {"source": "new", "main": None})
    forge = mirror_remote.fetch_main(data_dir, pid, main_branch, remote=remote, key=key or "") if remote else None
    with mirror.opened(data_dir, pid, main_branch) as m:
        mirror_import.drop_leftovers(m, main_branch)  # a crash can leave the lock of a ref written here
        held = _value(m, HOLDING)
        if not _value(m, f"refs/heads/{main_branch}"):
            words = (COMPARED, forge) if forge else ("-d", COMPARED)
            if gitsafe.run_mirror(m, "update-ref", *words).returncode != 0:
                raise mirror.MirrorUnavailable("git_failed")
            if held and gitsafe.run_mirror(m, "update-ref", "-d", HOLDING).returncode != 0:
                raise mirror.MirrorUnavailable("git_failed")  # else the import would keep the old one
    try:
        sha = mirror_import.import_main(data_dir, pid, main_branch, repo_path=repo_path)
    except mirror_import.ImportRefused as e:
        if e.category == "too_large":
            _record(conn, pid, "mirror import", {"outcome": "refused", "category": e.category})
        raise
    if sha != held or not _recorded(conn, pid, "mirror import", "sha", sha):
        _record(conn, pid, "mirror import", {"outcome": "imported", "sha": sha})
    with mirror.opened(data_dir, pid, main_branch) as m:
        mirror_import.drop_leftovers(m, main_branch)  # a crash while main was written leaves its lock
        taken = forge if forge and _ancestor(m, sha, forge) else None
        if taken:
            _set_main(m, main_branch, taken)
        else:
            rows, total = _ahead(m, sha, forge)
    if taken:
        _record(conn, pid, "mirror fetch", {"main": taken, "old": None}, "main_not_recorded")
        _drop_holding(data_dir, pid, main_branch)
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
            if main and main != sha:
                raise mirror.MirrorUnavailable("main_set")
            if not main:
                held = _value(m, HOLDING)
                if held != sha:
                    raise mirror.MirrorUnavailable("sha_mismatch" if held else "not_waiting")
                forge_sha = _value(m, COMPARED) or None
                _set_main(m, main_branch, sha)
        if main:  # confirmed before: only what that run could not finish
            _settle(conn, data_dir, pid, main_branch)
            return
        _record(conn, pid, "mirror confirm", {"sha": sha, "forge_sha": forge_sha}, "main_not_recorded")
        _drop_holding(data_dir, pid, main_branch)
    except mirror.MirrorUnavailable as e:
        if e.category == "missing":
            raise mirror.MirrorUnavailable("not_waiting") from None
        raise
