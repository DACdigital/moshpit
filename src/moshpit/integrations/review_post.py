"""Review rounds on a pull request. Every function here never raises: a host problem must not break the flow.

Round order: the review is saved to a file and posted as one review (post_round). When the builder fixes the
findings, each earlier comment gets a reply with the fix commit (reply_fixed). An approving review resolves the
threads that are still open (resolve_on_approve). Findings are not matched across rounds.
"""

import json
import logging
import sqlite3
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from moshpit import audit, db, stops
from moshpit.gitsafe import host_env, no_programs
from moshpit.integrations import config, forge, forge_config, task_push
from moshpit.privacy import agent_text

log = logging.getLogger(__name__)


NOTE_ACTION = "review posting"
NOTE_OFF = "review posting is off: no forge token that can be used. See forge.token in integrations.yaml and its token file"


def _last_note(conn: sqlite3.Connection, pid: str) -> dict:
    row = conn.execute("SELECT detail FROM audit_event WHERE project_id = ? AND action = ? ORDER BY id DESC LIMIT 1",
                       (pid, NOTE_ACTION)).fetchone()
    return json.loads(row["detail"]) if row else {}


def _forge_section_absent(conn: sqlite3.Connection, pid: str, data_dir: Path | str | None) -> bool:
    """True when the current config has no forge section for the project. A config that cannot be read is not
    absent: the stored note stays."""
    try:
        proj = config.project_strict(data_dir if data_dir is not None else config.data_dir_of(conn), pid)
    except config.ConfigError:
        return False
    return proj is None or proj.get("forge") is None


def review_note(conn: sqlite3.Connection, pid: str, data_dir: Path | str | None = None) -> str | None:
    """The one line for the project page: why review posting is off, or None. Read only: the last audit row and
    whether the config has a forge section (no forge mode, no token file), so a GET writes nothing. With no forge
    section in the current config there is no note, whatever the last row says."""
    if _forge_section_absent(conn, pid, data_dir):
        return None
    last = _last_note(conn, pid)
    return (last.get("reason") or NOTE_OFF) if last.get("outcome") == "off" else None


def _note_review_posting(conn: sqlite3.Connection, pid: str, reason: str | None, *,
                         absent: bool = False) -> None:
    """One audit row per change of state (the last row is the memory): "off" with its reason when posting stops (no
    token, or a section that is not approved or invalid), "on" when it is back, "absent" when the forge section is
    gone while the last row still says off, so the off-note does not survive the section. A repeated check writes
    nothing. Inside the caller's open transaction nothing is written (the row commits): the next call outside one
    writes it."""
    if conn.in_transaction:
        log.info("review posting note not written: the call came inside an open transaction")
        return
    last = _last_note(conn, pid)
    was_off = last.get("outcome") == "off"
    if absent:
        if not was_off:
            return  # nothing to clear: a project that never said off stays without a row
        detail = {"outcome": "absent"}
    else:
        if reason is None and not was_off:
            return
        if reason is not None and was_off and last.get("reason") == reason:
            return
        detail = ({"outcome": "off", "reason": reason} if reason is not None
                  else {"outcome": "on", "reason": "review posting is on"})
    audit.record(conn, pid, NOTE_ACTION, "project", pid, detail, actor_type="moshpit", actor_id="moshpit")
    conn.commit()


def _off_reason(mode: forge_config.ForgeMode, token: str | None) -> str | None:
    """Why review posting is off, or None when it is on. The token reasons share one text; an unapproved or invalid
    section says so (the text comes from the config check and carries no path or token)."""
    if token is not None:
        return None
    if mode.code == "not_approved":
        return mode.reason  # a whole sentence of its own: no prefix, so no capital in the middle of the line
    if mode.code == "invalid" and not mode.reason.startswith("forge.token"):
        return f"review posting is off: {forge.safe_reason(mode.reason)}"
    return NOTE_OFF


def _usable_token(mode: forge_config.ForgeMode) -> str | None:
    """The one place that decides when there is a token to use: forge mode is on and the token file is readable.
    There is no other source (no login of the machine, no environment)."""
    if not mode.on or mode.config is None:
        return None
    try:
        return mode.config.token()
    except ValueError:  # TokenFileError
        return None


def host_for(conn: sqlite3.Connection, project: dict, data_dir: Path | str,
             runner: forge.Runner = forge.default_runner) -> forge.Forge | None:
    """The host of the project's pull requests. Which repository and which host come from the project's forge
    section and push.remote, never from the clone (an agent writes there). None when the project has no forge
    section, or when there is no usable token: then the round is kept in moshpit and nothing is posted. One note
    says why, and a removed section removes the note again."""
    mode = forge_config.forge_mode(conn, project)
    if mode.code == "absent":
        _note_review_posting(conn, project["id"], None, absent=True)
        return None
    token = _usable_token(mode)
    _note_review_posting(conn, project["id"], _off_reason(mode, token))
    if token is None or mode.config is None:
        return None
    return forge.for_config(mode.config, runner, project["repo_path"], token=token, data_dir=data_dir)


def _err(e: Exception) -> str:
    return forge.safe_reason(agent_text(f"{type(e).__name__}: {e}"))


def _skip(conn, pid, tid, uid, outcome: str, detail: dict) -> dict:
    try:
        audit.record(conn, pid, "review not posted", "task", tid, {"review": uid, "outcome": outcome, **detail},
                     actor_type="moshpit", actor_id="moshpit")
        conn.commit()
    except Exception:  # the database that failed may be the reason we are here; the caller still gets the outcome
        log.exception("audit of the skipped review failed")
    return {"outcome": outcome, **detail}


def _save(conn, pid, tid, uid, pr, review_id, comments: dict, blocking: list) -> None:
    """Insert the round's row, or update it when an earlier try left a partial one. `review_id` NULL means partial:
    the discussions are on the pull request but the round's own post (the summary note) is not known yet. Replies and
    resolves are asked for again, so comments added by a retry are answered; answered ones are skipped by id."""
    conn.execute("INSERT INTO review_post (project_id, review_uid, task_id, pr, github_review_id, comments, blocking,"
                 " created_at) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(review_uid) DO UPDATE SET"
                 " github_review_id = excluded.github_review_id, comments = excluded.comments,"
                 " blocking = excluded.blocking, replied = 0, resolved = 0",
                 (pid, uid, tid, pr, review_id, json.dumps({str(k): v for k, v in comments.items()}),
                  json.dumps(blocking), db.now()))
    conn.commit()


def _save_twice(conn, pid, tid, uid, pr, review_id, comments: dict, blocking: list) -> None:
    """The row write after a post. A database error is tried once more: the post cannot be undone."""
    try:
        _save(conn, pid, tid, uid, pr, review_id, comments, blocking)
    except Exception:
        log.exception("review row write failed, trying once more")
        conn.rollback()
        _save(conn, pid, tid, uid, pr, review_id, comments, blocking)


def _audit_posted(conn, pid, tid, uid, pr, comments: int, unknown: bool) -> None:
    """The success audit of a posted round, best effort and written once: the row's `audited` flag says it is done, a
    later call for the same round writes it again when it failed. Never raises."""
    try:
        if conn.execute("SELECT audited FROM review_post WHERE review_uid = ?", (uid,)).fetchone()["audited"]:
            return
        audit.record(conn, pid, "posted review", "task", tid,
                     {"review": uid, "pr": pr, "comments": comments, "comment_ids_unknown": unknown},
                     actor_type="moshpit", actor_id="moshpit")
        conn.execute("UPDATE review_post SET audited = 1 WHERE review_uid = ?", (uid,))
        conn.commit()
    except Exception:
        log.exception("audit of the posted review failed")
        try:
            conn.rollback()
        except Exception:
            pass


def _finish(conn, pid, tid, uid, pr, review: dict, branch: str, host: forge.Forge, comments: int,
            unknown: bool = False) -> dict:
    """What follows a round that is on the pull request: its audit, and for an approval the resolve of the earlier
    rounds' threads. The two do not depend on each other, and both can run again on a later call."""
    _audit_posted(conn, pid, tid, uid, pr, comments, unknown)
    out = {"outcome": "posted", "pr": pr}
    if review.get("verdict") == "approve":  # earlier rounds only: this approval's own comments stay open
        done = resolve_on_approve(conn, pid, tid, branch, host, exclude_uid=uid)
        if done.get("held"):  # a later call for this round finds it posted and resolves
            return {"outcome": "held"}
        out["resolved"] = done["resolved"]
    return out


def not_posted(conn: sqlite3.Connection, pid: str, now: datetime | None = None) -> list[dict]:
    """For the project page: the tasks whose newest review round was not posted because of a credential in it, or because
    the host refused it or every try failed. A done task is shown for `DONE_SHOWN`: nothing else would end its notice."""
    newest = {t.task: t for t in _tries(conn, pid).values()}  # the round noted last wins
    since = (now or datetime.now(UTC)) - DONE_SHOWN
    marks = ",".join("?" * len(task_push.PUSHABLE))
    rows = conn.execute(f"SELECT id, title, status FROM task WHERE project_id = ? AND status IN ({marks}, 'done') ORDER BY rowid",
                        (pid, *task_push.PUSHABLE)).fetchall()
    return [{"id": r["id"], "title": r["title"], "text": f"The review was not posted: {t.never}. You can read the review in moshpit."}
            for r in rows if (t := newest.get(r["id"])) and t.never
            and (r["status"] != "done" or datetime.fromisoformat(t.ts) >= since)]


def post_round(conn: sqlite3.Connection, data_dir, pid: str, tid: str, uid: str, review: dict, branch: str,
               host: forge.Forge | None) -> dict:
    """Save the review to a file, then post it from that file on the pull request of `branch`. With
    `review_posting: {enabled: false}` in integrations.yaml nothing is saved or sent; the round gets one audit entry.
    A round is posted once: its text ends with a hidden marker, and before posting, the pull request is searched for
    that marker. A round found there is recorded from it, not posted again (also after a database error). While a person's
    stop holds, the outcome is `held`: the caller calls again with the saved review when it is over. A credential anywhere in
    the review: no part of it is posted. A search that fails is a failed try, not a no."""
    try:
        if not config.review_posting_enabled(data_dir, pid):
            return _skip(conn, pid, tid, uid, "disabled", {})
    except Exception as e:  # ConfigError, or anything else the config read can raise: audited, never raised
        return _skip(conn, pid, tid, uid, "invalid_config", {"error": _err(e)})
    try:
        path = forge.save_review(data_dir, pid, tid, uid, review)
        if host is None:
            return _skip(conn, pid, tid, uid, "no_forge", {})
        if stops.holds_posts(conn, pid, tid):
            return _held(conn, pid, tid, uid)
        forge.refuse_credential(review)
        prior = conn.execute("SELECT pr, github_review_id, comments FROM review_post WHERE review_uid = ?", (uid,)).fetchone()
        if prior and prior["github_review_id"] is not None:  # this round is on the PR already: never post it twice
            return _finish(conn, pid, tid, uid, prior["pr"], review, branch, host, len(json.loads(prior["comments"])))
        pr = host.find_pr(branch)
        if pr is None:
            return _skip(conn, pid, tid, uid, "no_pr", {"branch": branch})
        # A host without an atomic review (GitLab) posts one comment at a time. Each is recorded when it exists, so a
        # retry of this round (same uid) continues with the missing ones.
        known = {int(k): v for k, v in json.loads(prior["comments"]).items()} if prior else {}

        def record(index: int, comment_id: int) -> None:
            known[index] = comment_id
            try:
                _save(conn, pid, tid, uid, pr, None, known, [])
            except Exception:
                log.exception("review row write failed; the comment is kept for the round's final write")
                conn.rollback()

        # On the PR already? Adopt it. A late round looks for its first try too, which had inline comments.
        posted = host.find_posted(pr, {**forge.load_review(path), "late": None}, uid, known)
        if posted is None:
            posted = host.post_review(pr, forge.load_review(path), uid, done=dict(known), on_comment=record)
    except forge.Stopped:
        return _held(conn, pid, tid, uid)
    except forge.CredentialFound as e:
        return _skip(conn, pid, tid, uid, "credential", {"kind": e.kind})
    except Exception as e:
        return _failed(conn, pid, tid, uid, e)
    # The review is on the PR now: whatever happens next, the round counts as posted and is never posted twice.
    comments = {str(k): v for k, v in posted["comments"].items()}
    findings = review.get("findings") or []
    blocking = [v for k, v in comments.items() if int(k) < len(findings) and findings[int(k)].get("severity") == "blocking"]
    try:
        _save_twice(conn, pid, tid, uid, pr, posted["review_id"], comments, blocking)
    except Exception as e:  # a retry finds the round by its marker and records it then
        return _failed(conn, pid, tid, uid, e, posted=True)
    return _finish(conn, pid, tid, uid, pr, review, branch, host, len(comments), bool(posted.get("unknown_comments")))


LATE_ACTION = "posting review later"  # written before a late post: one that never ended counts as a failed try
MAX_TRIES = 3
DONE_SHOWN = timedelta(days=7)  # how long the project page tells of a done task whose review was not posted
WAIT_S = (300, 3600)  # after the first and the second failure; a post that was taken shows on the host by then


def _can_pass(e: Exception) -> bool:
    """No answer, a server error or a rate limit: a later try can work. Any other answer of the host is a no."""
    status = e.status if isinstance(e, forge.ForgeError) else None
    return status is None or status >= 500 or status in (408, 429) or bool(getattr(e, "rate_limited", False))


@dataclass
class _Tries:
    """What the audit log says of the posting of one round."""
    task: str = ""
    failed: int = 0
    open: bool = False  # a late try began and its end is not noted: counted as failed until it is
    outcome: str = ""
    ts: str = ""
    never: str = ""  # why no other try is made and a person must know: a credential, a refusal, too many tries

    def due(self, now: datetime) -> bool:
        if self.outcome != "failed":
            return self.outcome in ("no_pr", "held")
        wait = WAIT_S[min(self.failed, len(WAIT_S)) - 1]
        return not self.never and (now - datetime.fromisoformat(self.ts)).total_seconds() >= wait


def _tries(conn: sqlite3.Connection, pid: str, tid: str | None = None) -> dict[str, _Tries]:
    """By review uid, of one task or of the project; the round noted first comes first. The note of a fix reply that a bad
    config stopped names no review: it is no try."""
    out: dict[str, _Tries] = {}
    for r in conn.execute("SELECT action, ts, object_id, detail FROM audit_event WHERE action IN ('review not posted', 'posted review', ?)"
                          " AND project_id = ? AND (? IS NULL OR object_id = ?) ORDER BY id", (LATE_ACTION, pid, tid, tid)):
        detail, late = json.loads(r["detail"]), r["action"] == LATE_ACTION
        if not detail.get("review"):
            continue
        t = out.setdefault(detail["review"], _Tries(r["object_id"]))
        outcome = "failed" if late else detail.get("outcome", "posted")
        t.failed += (outcome == "failed") - t.open  # the end of a late try replaces its begin
        t.open, t.outcome, t.ts = late, outcome, r["ts"]
        t.never = f"its text has a credential ({detail['kind']})" if outcome == "credential" else detail.get("gave_up", "")
    return out


def _failed(conn: sqlite3.Connection, pid: str, tid: str, uid: str, e: Exception, **more: bool) -> dict:
    """The end of a failed try. `gave_up` says why there is no other one; the project page shows it."""
    t = _tries(conn, pid, tid).get(uid, _Tries(tid))
    detail = {"error": _err(e), **more}
    if not _can_pass(e):
        detail["gave_up"] = f"the host refused it (HTTP {getattr(e, 'status', None)})"
    elif t.failed + (not t.open) >= MAX_TRIES:
        detail["gave_up"] = f"it failed {MAX_TRIES} times"
    return _skip(conn, pid, tid, uid, "failed", detail)


def is_posted(conn: sqlite3.Connection, uid: str) -> bool:
    return bool(conn.execute("SELECT 1 FROM review_post WHERE review_uid = ? AND github_review_id IS NOT NULL", (uid,)).fetchone())


def _commits(conn: sqlite3.Connection, pid: str) -> dict[str, str]:
    """Run -> the commit that the reviewer in that run was told to read."""
    return {r["run"]: r["sha"] for r in conn.execute(
        "SELECT json_extract(detail, '$.run') AS run, json_extract(detail, '$.commit') AS sha FROM audit_event"
        " WHERE project_id = ? AND action = 'started review' AND sha IS NOT NULL", (pid,))}


def _waiting(conn: sqlite3.Connection, now: datetime, pid: str, tid: str | None = None) -> list[tuple[sqlite3.Row, str, _Tries]]:
    """(review, its commit, its tries) of each task of the project, or of one, whose newest round is to be posted
    now: the last try found no pull request, was stopped, or failed long enough ago. A round with no note at all was cut
    off in its first try. Not for a cancelled task, and not when the reviewed commit is not known."""
    rows = conn.execute(
        "SELECT r.*, t.branch FROM review r JOIN task t ON t.project_id = r.project_id AND t.id = r.task_id"
        " WHERE t.status != 'cancelled' AND r.project_id = ? AND (? IS NULL OR r.task_id = ?) AND r.rowid = (SELECT MAX(n.rowid)"
        " FROM review n WHERE n.project_id = r.project_id AND n.task_id = r.task_id)", (pid, tid, tid)).fetchall()
    tries, commits, out = _tries(conn, pid, tid), _commits(conn, pid), []
    for r in rows:
        sha, t = commits.get(r["run_id"]), tries.get(r["uid"]) or _Tries(r["task_id"], 1, True, "failed", r["created_at"])
        if sha and t.due(now) and not is_posted(conn, r["uid"]):
            out.append((r, sha, t))
    return out


def to_retry(conn: sqlite3.Connection, now: datetime) -> list[tuple[str, str]]:
    """The tasks with a round whose failed or stopped post is to be tried again now. A project whose records cannot be
    read is left out: it must not stop the others."""
    out = []
    for p in conn.execute("SELECT id FROM project ORDER BY id").fetchall():
        try:
            out += [(p["id"], r["task_id"]) for r, _, t in _waiting(conn, now, p["id"]) if t.outcome != "no_pr"]
        except Exception:
            log.exception("the late posts of project %s cannot be read", p["id"])
    return out


def drop_replaced(conn: sqlite3.Connection, pid: str, tid: str) -> None:
    """Only the newest review of a task goes out: an older one that still waits is dropped, with one audit row."""
    tries, commits = _tries(conn, pid, tid), _commits(conn, pid)
    older = conn.execute("SELECT uid, run_id FROM review WHERE project_id = ? AND task_id = ? ORDER BY rowid DESC LIMIT -1 OFFSET 1",
                         (pid, tid)).fetchall()
    for r in older:
        t = tries.get(r["uid"])
        waits = t.outcome in ("no_pr", "held", "failed") if t else r["run_id"] in commits
        if waits and not is_posted(conn, r["uid"]):
            _skip(conn, pid, tid, r["uid"], "replaced", {})


def post_late(conn: sqlite3.Connection, data_dir, pid: str, tid: str,
              host_of: Callable[[], forge.Forge | None], now: datetime | None = None) -> None:
    """Post the newest round of the task when it could not be posted at the end of its review (`_waiting`) and it may work
    now. It says which commit it is for. Nothing is tried or written while posting is off, there is no host or a person's
    stop holds. The caller holds the task's post lock."""
    try:
        waiting = _waiting(conn, now or datetime.now(UTC), pid, tid)
        if not waiting or not config.review_posting_enabled(data_dir, pid) or stops.holds_posts(conn, pid, tid):
            return
        host = host_of()
        if host is None:
            return
        drop_replaced(conn, pid, tid)
        [(r, sha, tries)] = waiting
        if tries.open and _failed(conn, pid, tid, r["uid"], forge.ForgeError("moshpit ended during the post")).get("gave_up"):
            return
        audit.record(conn, pid, LATE_ACTION, "task", tid, {"review": r["uid"], "commit": sha},
                     actor_type="moshpit", actor_id="moshpit")
        conn.commit()
        review = {"verdict": r["verdict"], "summary": r["summary"], "findings": json.loads(r["findings"]), "late": sha}
        post_round(conn, data_dir, pid, tid, r["uid"], review, r["branch"], host)
    except Exception:
        log.exception("late post of the review round failed")


def _held(conn: sqlite3.Connection, pid: str, tid: str, uid: str) -> dict:
    """A stop came before the post. The note tells it from a post that was cut off: it is no failed try."""
    return {"outcome": "held"} if is_posted(conn, uid) else _skip(conn, pid, tid, uid, "held", {})


def _posting_on(conn: sqlite3.Connection, pid: str, tid: str) -> bool:
    """The review_posting switch for replies and resolves of earlier rounds. A config that cannot be read or is
    invalid counts as off, and is audited as invalid_config."""
    try:
        return config.review_posting_enabled(config.data_dir_of(conn), pid)
    except Exception as e:
        audit.record(conn, pid, "review not posted", "task", tid, {"outcome": "invalid_config", "error": _err(e)},
                     actor_type="moshpit", actor_id="moshpit")
        conn.commit()
        return False


def _rows(conn, pid, tid, column, action: str):
    """The posted rounds that still need `column` (replied or resolved). A partial round (no review id: its summary
    note is not known to exist) is left alone, and the skip gets one audit row."""
    rows = conn.execute(f"SELECT * FROM review_post WHERE project_id = ? AND task_id = ? AND {column} = 0 ORDER BY rowid",
                        (pid, tid)).fetchall()
    partial = [r for r in rows if r["github_review_id"] is None]
    if partial:
        audit.record(conn, pid, action, "task", tid, {"outcome": "round_incomplete", "rounds": len(partial)},
                     actor_type="moshpit", actor_id="moshpit")
        conn.commit()
    return [r for r in rows if r["github_review_id"] is not None]


def sha_on_remote(repo: str | Path, sha: str) -> bool:
    """True when a remote-tracking branch contains the commit, so a link to it works on the host."""
    r = subprocess.run(["git", "-C", str(repo), *no_programs(repo), "branch", "-r", "--contains", sha], capture_output=True, text=True,
                       env=host_env(repo))
    return r.returncode == 0 and bool(r.stdout.strip())


def reply_fixed(conn: sqlite3.Connection, pid: str, tid: str, sha: str, branch: str,
                host: forge.Forge | None, pushed: bool = False) -> dict:
    """Reply on every comment (blocking or advisory) of the posted rounds that have no reply yet. Each reply is
    recorded on its own, so a retry after a failure does not repeat the ones that went through. `pushed`: the
    commit is on the remote branch; if not, the reply does not name it."""
    n = 0
    text = (f"Fixed in {sha}." if pushed else "Fixed in the next push.") + " A new review follows."
    try:
        if host is None or not _posting_on(conn, pid, tid):
            return {"replied": 0}
        if stops.holds_posts(conn, pid, tid):
            return {"replied": 0, "held": True}
        for row in _rows(conn, pid, tid, "replied", "review reply skipped"):
            done = json.loads(row["replied_ids"])
            for cid in json.loads(row["comments"]).values():
                if cid in done:
                    continue
                host.reply(row["pr"], cid, text)
                done.append(cid)
                n += 1
                conn.execute("UPDATE review_post SET replied_ids = ? WHERE review_uid = ?",
                             (json.dumps(done), row["review_uid"]))
                conn.commit()
            conn.execute("UPDATE review_post SET replied = 1 WHERE review_uid = ?", (row["review_uid"],))
            conn.commit()
        if n:
            audit.record(conn, pid, "replied to review comments", "task", tid, {"count": n, "commit": sha},
                         actor_type="moshpit", actor_id="moshpit")
            conn.commit()
    except forge.Stopped:  # the replies that went out are recorded
        return {"replied": n, "held": True}
    except Exception as e:
        audit.record(conn, pid, "review reply failed", "task", tid, {"error": _err(e), "replied": n},
                     actor_type="moshpit", actor_id="moshpit")
        conn.commit()
    return {"replied": n}


def resolve_on_approve(conn: sqlite3.Connection, pid: str, tid: str, branch: str, host: forge.Forge | None,
                       exclude_uid: str | None = None) -> dict:
    """Resolve the open threads of the task's earlier posted rounds. `exclude_uid`: the approving review that is
    being posted now; its own comments stay open."""
    n = 0
    try:
        if host is None or not _posting_on(conn, pid, tid):
            return {"resolved": 0}
        if stops.holds_posts(conn, pid, tid):
            return {"resolved": 0, "held": True}
        by_pr: dict[int, list[int]] = {}
        rows = [r for r in _rows(conn, pid, tid, "resolved", "review resolve skipped") if r["review_uid"] != exclude_uid]
        for row in rows:
            by_pr.setdefault(row["pr"], []).extend(json.loads(row["comments"]).values())
        for pr, ids in by_pr.items():
            if ids:
                n += host.resolve_threads(pr, ids)
        for row in rows:
            conn.execute("UPDATE review_post SET resolved = 1 WHERE review_uid = ?", (row["review_uid"],))
        conn.commit()
        if n:
            audit.record(conn, pid, "resolved review threads", "task", tid, {"count": n},
                         actor_type="moshpit", actor_id="moshpit")
            conn.commit()
    except forge.Stopped:
        return {"resolved": n, "held": True}
    except Exception as e:
        try:
            audit.record(conn, pid, "review resolve failed", "task", tid, {"error": _err(e)},
                         actor_type="moshpit", actor_id="moshpit")
            conn.commit()
        except Exception:
            log.exception("audit of the failed resolve failed")
            try:
                conn.rollback()
            except Exception:
                pass
    return {"resolved": n}
