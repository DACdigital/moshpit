"""GitHub's main comes back into the project's main: fetched into the push mirror, copied into the project repo, then joined
there by a fast-forward or a merge commit. The project's main never drops a commit. What a person must decide changes
nothing: the reason is on the project page (`note`), and the next look tries again."""

import json
import sqlite3
import threading
from collections.abc import Callable

from moshpit import audit, db, gitsafe, mirror, mirror_remote, sandbox, stops
from moshpit.events import EventBus
from moshpit.flow import forge_flow, merge, merge_guard
from moshpit.flow.gitio import REPO_LOCK, branch_sha, git
from moshpit.gates import approvals
from moshpit.gates.errors import GateError
from moshpit.integrations import config, task_push
from moshpit.privacy import scrub_paths
from moshpit.flow.hygiene import display_keys

ACTION = "github main"  # the audit action of a look that found something new
_HELD = {"outcome": "held", "code": "HELD", "text": ""}


class _NeedsPerson(Exception):
    """GitHub's main changes the project's setup, and no person said yes to that. `payload` is what the card shows."""

    def __init__(self, payload: dict):
        super().__init__("NEEDS_PERSON")
        self.payload = payload


class _Held(Exception):
    """A person stopped or paused the project, or the server stops: main stays where it is."""


def settings(conn: sqlite3.Connection, pid: str) -> task_push._Settings | None:
    """The push settings of the project (`remote`, `key`), or None when the push is off."""
    return task_push._settings(conn, config.data_dir_of(conn), pid, "task/any")


def _last(conn: sqlite3.Connection, pid: str, *outcomes: str) -> dict:
    marks = ",".join("?" * len(outcomes))
    row = conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND action = ?"
                       + (f" AND json_extract(detail, '$.outcome') IN ({marks})" if outcomes else "")
                       + " ORDER BY rowid DESC LIMIT 1", (pid, ACTION, *outcomes)).fetchone()
    return json.loads(row["detail"]) if row else {}


def note(conn: sqlite3.Connection, pid: str) -> str:
    """Why the project's main does not have GitHub's main, for the project page. "" when nothing is wrong."""
    last = _last(conn, pid)
    return last["text"] if last.get("outcome") in ("refused", "failed") else ""


def on_page(conn: sqlite3.Connection, project: dict) -> list[dict]:
    """The note as an entry of the project page's list of work that did not arrive: it belongs to no task."""
    text = note(conn, project["id"]) if forge_flow._wanted(conn, project) else ""
    return [{"id": "", "title": "GitHub's main", "text": text}] if text else []


def take(conn: sqlite3.Connection, project: dict, *, bus: EventBus | None = None,
         stopping: threading.Event | None = None) -> dict | None:
    """Look at GitHub's main and join it. None when the project has no forge set up. Else `outcome`: taken, same (nothing
    new), refused (a person has to do something; for a change of the setup there is a card), failed (GitHub or git could
    not be read) or held (a stop). Never raises on what git or GitHub does. Call it with no transaction open: it waits for the network."""
    pid, mode = project["id"], forge_flow._wanted(conn, project)
    if mode is None or not mode.on:
        return None

    def ask() -> None:
        if stops.holds_posts(conn, pid) or (stopping and stopping.is_set()):
            raise _Held
    sha = None
    try:
        ask()
        with sandbox.stoppable(stopping or threading.Event()):
            sha = _fetched(conn, project)
        out = _join(conn, project, sha, ask)
    except _Held:
        return dict(_HELD)
    except _NeedsPerson as e:
        return _ask_person(conn, bus, pid, e.payload)
    except GateError as e:
        known = e.code != "GIT_FAILED"  # git's own words can name a path
        out = _out("refused", e.code, sha, scrub_paths(e.message) if known else "git could not read the project repo")
    except task_push._Stop as e:
        out = _out("failed", e.code, sha, e.text)
    except mirror.MirrorUnavailable as e:
        out = _out("failed", e.category.upper(), sha, mirror.MESSAGES[e.category])
    except (gitsafe.RunnerError, config.ConfigError):
        out = _out("failed", "GIT_FAILED", sha, "git could not copy it into the project repo")
    if out["code"] in _NO_CARD:
        closed = approvals.withdraw_github_main(conn, pid, note="GitHub's main does not need this card any more")
    else:
        closed = []
    _record(conn, pid, out)
    for card in closed:
        approvals.publish(bus, "decided", card)
    return out


def _decided(conn: sqlite3.Connection, pid: str, payload: dict) -> dict | None:
    """The last card for this commit with this very change. The same commit is another change once main has moved."""
    row = conn.execute("SELECT id, status FROM approval WHERE project_id = ? AND gate = 'merge' AND task_id IS NULL"
                       " AND json_extract(payload, '$.github_main') = ? AND json_extract(payload, '$.config_digest') = ?"
                       " ORDER BY rowid DESC LIMIT 1", (pid, payload["github_main"], payload["config_digest"])).fetchone()
    return dict(row) if row else None


def _ask_person(conn: sqlite3.Connection, bus: EventBus | None, pid: str, payload: dict) -> dict:
    """The card for this change, once, and the note that names it: one write. A card for another change is closed."""
    events: list = []
    db.begin_write(conn)
    try:
        card = _decided(conn, pid, payload)
        if card and card["status"] == "approved":  # decided since the check: the look that follows the yes takes it
            return _out("refused", "NEEDS_PERSON", payload["github_main"])
        if card is None or card["status"] not in ("open", "rejected"):
            closed = approvals.withdraw_github_main(conn, pid, note="GitHub's main has another change now")
            raised = approvals.raise_gate(conn, bus, pid, "merge", "Take the change of the project setup from GitHub's main",
                                          payload=payload, defer=events).approval
            assert raised is not None  # for a person only, so never denied
            card = raised
        else:
            closed = []
        files = ", ".join(payload["config_changed"])
        why, then = ((f"a person rejected its change of the project setup in {card['id']} ({files})", "")
                     if card["status"] == "rejected" else
                     (f"it changes the project setup ({files}), and only a person may take that", f" Decide {card['id']}."))
        out = _out("refused", "NEEDS_PERSON", payload["github_main"], why, then)
        _record(conn, pid, out)
    finally:
        if conn.in_transaction:
            conn.rollback()
    for card in closed:
        approvals.publish(bus, "decided", card)
    for event, raised in events:
        approvals.publish(bus, event, raised)
    return out


_NO_CARD = ("OK", "SAME", "CONFLICT", "MERGE_HYGIENE")  # what these found needs no card; any other look leaves it open
_AGAIN = " moshpit tries again at its next look."


def _out(outcome: str, code: str, sha: str | None, why: str = "", then: str = _AGAIN) -> dict:
    return {"outcome": outcome, "code": code, "commit": sha,
            "text": f"GitHub's main is not in the project's main: {why}.{then}" if why else ""}


def _record(conn: sqlite3.Connection, pid: str, out: dict) -> None:
    """One row for each new state: a look that finds the same again adds none."""
    if _last(conn, pid) != out:
        audit.record(conn, pid, ACTION, "project", pid, out, actor_type="moshpit", actor_id="moshpit")
    conn.commit()


def _fetched(conn: sqlite3.Connection, project: dict) -> str:
    """GitHub's main, with its commits in the mirror and in the project repo. No lock of the database or of the repo is held."""
    pid, repo, main = project["id"], project["repo_path"], project["main_branch"]
    data_dir, push = config.data_dir_of(conn), settings(conn, pid)
    if data_dir is None or push is None:
        raise task_push._Stop("skipped", "SETTINGS_CHANGED", "the push settings changed")
    sha = mirror_remote.fetch_main(data_dir, pid, main, remote=push.remote, key=push.key)
    if _has(repo, sha, branch_sha(repo, main)):
        return sha
    seen = _last(conn, pid, "taken", "same").get("commit")
    if seen and not mirror_remote.contains(data_dir, pid, main, sha=sha, older=seen):
        raise GateError(409, "REWRITTEN", "it no longer has a commit that moshpit took from it, so somebody rewrote it. "
                        f"Look at it, then merge it into {main} in the project repo yourself")
    with mirror.opened(data_dir, pid, main) as m:
        if gitsafe.fetch_to_project(m, repo, sha).returncode != 0:
            raise gitsafe.RunnerError("the copy failed")
    return sha


def _has(repo: str, sha: str, main_sha: str) -> bool:
    return git(repo, "merge-base", "--is-ancestor", sha, main_sha, check=False).returncode == 0


def _join(conn: sqlite3.Connection, project: dict, sha: str, ask: Callable[[], None]) -> dict:
    """Under the locks of a local merge, in the same order: the database, then the repo."""
    db.begin_write(conn)
    try:
        with REPO_LOCK:
            ask()
            return _merge(conn, project, sha)
    finally:
        conn.rollback()  # nothing was written


def _merge(conn: sqlite3.Connection, project: dict, sha: str) -> dict:
    repo, main = project["repo_path"], project["main_branch"]
    main_sha = branch_sha(repo, main)
    if _has(repo, sha, main_sha):
        return _out("same", "SAME", sha)
    merge.require_checkout(repo, main)
    seen = merge_guard.preview(repo, main_sha, sha)
    if own := merge_guard.moshpit_paths(seen.changes, project["worktree_dir"]):
        raise GateError(409, "MERGE_HYGIENE", f"it has files in a folder of moshpit: {', '.join(own)}")
    if seen.conflict:  # before the card: a yes would not help
        raise GateError(409, "CONFLICT", f"both changed {', '.join(display_keys(seen.files))}. Merge it into {main} in the "
                        "project repo yourself")
    if setup := merge_guard.config_changes(repo, main_sha, seen).payload():
        card = _decided(conn, project["id"], setup | {"github_main": sha})
        if card is None or card["status"] != "approved":
            raise _NeedsPerson(setup | {"github_main": sha, "main_head": main_sha})
    if paths := merge_guard.in_the_way(repo, main_sha, seen.changes):
        raise GateError(409, "MERGE_BLOCKED", "the project folder has files that git does not track where it writes: "
                        f"{', '.join(display_keys(paths))}. Move them somewhere else")
    how = ["--ff-only"] if _has(repo, main_sha, sha) else ["--no-ff", "-m", f"Merge {main} from GitHub"]
    r = git(repo, "-c", "user.name=moshpit", "-c", "user.email=moshpit@localhost", "merge", *how, sha, check=False)
    if r.returncode != 0:
        git(repo, "merge", "--abort", check=False)
    if r.returncode != 0 or not _has(repo, sha, branch_sha(repo, main)):
        raise GateError(409, "MERGE_FAILED", "git could not merge it. Look at `git status` in the project repo")
    return _out("taken", "OK", sha)
