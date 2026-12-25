"""GitHub's main comes back into the project's main: fetched into the push mirror, copied into the project repo, then joined
there by a fast-forward or a merge commit. The project's main never drops a commit. What a person must decide changes
nothing: the reason is on the project page (`note`), and the next look tries again."""

import json
import sqlite3
import threading
from collections.abc import Callable

from moshpit import audit, db, gitsafe, mirror, mirror_remote, push_scan, sandbox, stops
from moshpit.flow import forge_flow, merge, merge_guard
from moshpit.flow.gitio import REPO_LOCK, branch_sha, git
from moshpit.flow.hygiene import GATES_FILE, display_keys
from moshpit.gates.errors import GateError
from moshpit.integrations import config, task_push
from moshpit.privacy import scrub_paths

ACTION = "github main"  # the audit action of a look that found something new
KEY_ACTION = "github main credential"  # one row for each credential found there
KEYS_LISTED = 20
SEEN_TRIED = 20  # the newest looks that the count tries
COUNT_S = 5  # one git call of the count
_HELD = {"outcome": "held", "code": "HELD", "text": ""}


class _Held(Exception):
    """A person stopped or paused the project, or the server stops: main stays where it is."""


class _Off(Exception):
    """A person switched the way back off during the look."""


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
    """The note, and a warning about credentials, as entries of the project page's list of work that did not arrive: they
    belong to no task."""
    if not forge_flow._wanted(conn, project):
        return []
    return [{"id": "", "title": "GitHub's main", "text": text}
            for text in (note(conn, project["id"]), _warning(conn, project["id"])) if text]


def ahead(conn: sqlite3.Connection, project: dict) -> dict | None:
    """`ahead`: how many commits of the project's main GitHub's main did not have at the last look; None when that is not
    known. `looked`: a look has seen a commit there. None when the project is not on GitHub. No network. It runs git, so
    never call it on the event loop."""
    mode = forge_flow._wanted(conn, project)
    if mode is None or not mode.on:
        return None
    seen = [r["sha"] for r in conn.execute(
        "SELECT json_extract(detail, '$.commit') AS sha FROM audit_event WHERE project_id = ? AND action = ?"
        " AND sha IS NOT NULL ORDER BY rowid DESC LIMIT ?", (project["id"], ACTION, SEEN_TRIED))]
    try:
        main_sha = branch_sha(project["repo_path"], project["main_branch"], timeout=COUNT_S)
        for sha in dict.fromkeys(seen):  # a commit that was not copied, as of a rewritten main, is not in the project repo
            r = git(project["repo_path"], "rev-list", "--count", f"{sha}..{main_sha}", check=False, timeout=COUNT_S)
            if r.returncode == 0:
                return {"ahead": int(r.stdout), "looked": True}
    except GateError:
        pass
    return {"ahead": None, "looked": bool(seen)}


def _warning(conn: sqlite3.Connection, pid: str) -> str:
    """The credentials found on GitHub's main. The next commit that is taken brings them in, so they are shown until the
    one after it."""
    rows = [json.loads(r["detail"]) for r in conn.execute(
        "SELECT detail FROM audit_event k WHERE project_id = ? AND action = ? AND (SELECT COUNT(*) FROM audit_event t"
        " WHERE t.project_id = k.project_id AND t.action = ? AND t.rowid > k.rowid"
        " AND json_extract(t.detail, '$.outcome') = 'taken') < 2 ORDER BY rowid", (pid, KEY_ACTION, ACTION))]
    found = [r["text"] for r in rows if r["kind"]]
    more = f", and {len(found) - KEYS_LISTED} more" if len(found) > KEYS_LISTED else ""
    why = "moshpit takes the commit all the same, because it is already on that server"
    return " ".join(
        ([f"GitHub's main has what looks like a credential: {', '.join(found[:KEYS_LISTED])}{more}. {why}. Replace the key at "
          "its provider: a commit that removes it does not help."] if found else [])
        + [f"GitHub's main was not fully checked for credentials: {r['text']}. {why}."
           for r in [r for r in rows if not r["kind"]][-1:] if r["text"]])


def _look_for_credentials(conn: sqlite3.Connection, project: dict, sha: str, stopped: Callable[[], bool]) -> None:
    """One row for each credential in what the project's main does not have yet, once. The value is in no row. A check
    that could not finish has a row with the reason, and the next one that can has a row without."""
    pid, repo = project["id"], project["repo_path"]
    main_sha = branch_sha(repo, project["main_branch"])
    if _has(repo, sha, main_sha):  # nothing to check, which is not a check of what came before
        return
    new: dict[tuple[str, str], dict] = {}
    failed = ""
    try:
        for f in push_scan.credentials_in_clone(repo, main_sha, sha):
            secret_name = f.in_name or push_scan.credential_in(f.file)
            file = "" if secret_name else display_keys([f.file])[0] if f.file else ""
            where = file or ("in a file name" if secret_name else "in a commit message")
            new.setdefault((where, f.pattern), {"commit": f.commit, "file": file, "kind": f.pattern,
                                                "text": f"{where} ({f.pattern})"})
    except push_scan.ScanFailed as e:
        if stopped():
            return
        failed = e.reason
    rows = [json.loads(r["detail"]) for r in conn.execute(
        "SELECT detail FROM audit_event WHERE project_id = ? AND action = ? ORDER BY rowid", (pid, KEY_ACTION))]
    known = {(d["commit"], d["text"]) for d in rows if d["kind"]}
    add = [d for d in new.values() if (d["commit"], d["text"]) not in known]
    last = next((d for d in reversed(rows) if not d["kind"]), {"text": ""})
    if failed != last["text"] or (failed and sha != last["commit"]):
        add.append({"commit": sha, "file": "", "kind": "", "text": failed})
    for d in add:
        audit.record(conn, pid, KEY_ACTION, "project", pid, d, actor_type="moshpit", actor_id="moshpit")
    conn.commit()


def take(conn: sqlite3.Connection, project: dict, *, stopping: threading.Event | None = None) -> dict | None:
    """Look at GitHub's main and join it. None when the project has no forge set up. Else `outcome`: taken, same (nothing
    new), refused (a person has to do something), failed (GitHub or git could not be read) or held (a stop). Never raises
    on what git or GitHub does. Call it with no transaction open: it waits for the network."""
    pid = project["id"]

    def ask() -> None:
        mode = forge_flow._wanted(conn, project)
        if mode is None or not mode.on:
            raise _Off
        if stopped() or stops.holds_posts(conn, pid):
            raise _Held

    def stopped() -> bool:
        return stopping is not None and stopping.is_set()
    sha = None
    try:
        ask()
        with sandbox.stoppable(stopping or threading.Event()):
            sha = _fetched(conn, project)
            _look_for_credentials(conn, project, sha, stopped)
        out = _join(conn, project, sha, ask)
    except _Held:
        return dict(_HELD)
    except _Off:
        return None
    except GateError as e:
        known = e.code != "GIT_FAILED"  # git's own words can name a path
        out = _out("refused", e.code, sha, scrub_paths(e.message.replace(project["repo_path"], "the project repo")) if known else "git could not read the project repo")
    except task_push._Stop as e:
        out = _out("failed", e.code, sha, e.text)
    except mirror.MirrorUnavailable as e:
        out = _out("failed", e.category.upper(), sha, mirror.MESSAGES[e.category])
    except (gitsafe.RunnerError, config.ConfigError):
        out = _out("failed", "GIT_FAILED", sha, "git could not copy it into the project repo")
    if out["outcome"] == "failed" and stopped():  # the stop killed the git call: no failure, the look is stored
        return dict(_HELD)
    newest = _last(conn, pid, "taken", "same").get("commit")
    if out["outcome"] == "same" and newest and _has(project["repo_path"], str(sha), newest):
        out["commit"] = newest  # GitHub went back to an older commit: the newest one it had stays the mark
    _record(conn, pid, out)
    return out


def _out(outcome: str, code: str, sha: str | None, why: str = "") -> dict:
    return {"outcome": outcome, "code": code, "commit": sha,
            "text": f"GitHub's main is not in the project's main: {why}. moshpit tries again at its next look." if why else ""}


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
    have = branch_sha(repo, main)
    if _has(repo, sha, have):
        return sha
    seen = _last(conn, pid, "taken", "same").get("commit")
    if seen and not mirror_remote.contains(data_dir, pid, main, sha=sha, older=seen):
        raise GateError(409, "REWRITTEN", "it no longer has a commit that moshpit took from it, so somebody rewrote it. "
                        f"Look at it, then merge it into {main} in the project repo yourself")
    with mirror.opened(data_dir, pid, main) as m:
        if gitsafe.fetch_to_project(m, repo, sha, have).returncode != 0:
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


def _only_a_person(conn: sqlite3.Connection, project: dict, main_sha: str, sha: str, seen: merge_guard.Preview) -> dict:
    """What of this change only a person may take, by the rules of a local merge (`merge.only_a_person`), without what a
    person approved before: the same content of a file that the merge gate of a task showed. An approval ends when its
    commit is in the project's main: what comes after that is a new change. {} when nothing is left."""
    repo = project["repo_path"]
    left = {c.path: c for c in seen.changes}
    for row in conn.execute("SELECT payload FROM approval WHERE project_id = ? AND gate = 'merge' AND status = 'approved'"
                            " AND decider_kind = 'human' ORDER BY rowid DESC", (project["id"],)).fetchall():
        gate = json.loads(row["payload"] or "{}")
        shown = {*(gate.get("dependency_files") or []), *(gate.get("config_changed") or [])}
        mine, head = [c for c in left.values() if {_name(c), *display_keys([_name(c)])} & shown], gate.get("head")
        if mine and head and _has(repo, head, head) and not _has(repo, head, main_sha):
            for c in merge_guard.same_in(repo, head, mine):
                del left[c.path]
    approved = frozenset(c.path for c in seen.changes if c.path not in left)
    found = merge.only_a_person(repo, main_sha, sha, seen, project["worktree_dir"], approved)
    names = {_name(c) for c in left.values()}  # a file that main has with the same content is no change here
    deps = [f for f in found.pop("dependency_files", []) if f in names]
    if GATES_FILE not in names:
        found.pop("gates_changed", None)
    return found | ({"dependency_files": deps} if deps else {})


def _name(c: merge_guard.Change) -> str:
    return c.path.decode(errors="replace")


def _merge(conn: sqlite3.Connection, project: dict, sha: str) -> dict:
    repo, main = project["repo_path"], project["main_branch"]
    main_sha = branch_sha(repo, main)
    if _has(repo, sha, main_sha):
        return _out("same", "SAME", sha)
    merge.require_checkout(repo, main)
    seen = merge_guard.preview(repo, main_sha, sha)
    if own := merge_guard.moshpit_paths(seen.changes, project["worktree_dir"]):
        raise GateError(409, "MERGE_HYGIENE", f"it has files in a folder of moshpit: {', '.join(display_keys(own))}")
    if seen.conflict:
        raise GateError(409, "CONFLICT", f"both changed {', '.join(display_keys(seen.files))}. Merge it into {main} in the "
                        "project repo yourself")
    if asks := _only_a_person(conn, project, main_sha, sha, seen):
        what = [f"{name} ({', '.join(display_keys(asks[key]))})" for key, name in
                (("config_changed", "the project setup"), ("dependency_files", "the dependencies")) if asks.get(key)]
        raise GateError(409, "NEEDS_PERSON", f"it changes {' and '.join(what)}, and only a person may take that. Look at the "
                        f"change, then merge it into {main} in the project repo yourself")
    if paths := merge_guard.in_the_way(repo, main_sha, seen.changes):
        raise GateError(409, "MERGE_BLOCKED", "the project folder has files that git does not track where it writes: "
                        f"{', '.join(display_keys(paths))}. Move them somewhere else")
    how = ["--ff-only"] if _has(repo, main_sha, sha) else ["--no-ff", "-m", f"Merge {main} from GitHub"]
    try:
        merge.merge_checked(repo, main, sha, seen, *how)
    except merge.MergeStopped:
        raise GateError(409, "MERGE_FAILED", "git could not merge it. Look at `git status` in the project repo") from None
    return _out("taken", "OK", sha)
