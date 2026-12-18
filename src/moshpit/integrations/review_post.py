"""Review rounds on a pull request. Every function here never raises: a host problem must not break the flow.

Round order: the review is saved to a file and posted as one review (post_round). When the builder fixes the
findings, each earlier comment gets a reply with the fix commit (reply_fixed). An approving review resolves the
threads that are still open (resolve_on_approve). Findings are not matched across rounds.
"""

import json
import sqlite3
import subprocess
from pathlib import Path

from moshpit import audit, db
from moshpit.integrations import config, forge
from moshpit.privacy import git_env


def origin_url(repo: str | Path) -> str:
    r = subprocess.run(["git", "-C", str(repo), "remote", "get-url", "origin"], capture_output=True, text=True,
                       env=git_env())
    return r.stdout.strip() if r.returncode == 0 else ""


def _err(e: Exception) -> str:
    return forge.clean(f"{type(e).__name__}: {e}")[:300]


def _skip(conn, pid, tid, uid, outcome: str, detail: dict) -> dict:
    audit.record(conn, pid, "review not posted", "task", tid, {"review": uid, "outcome": outcome, **detail},
                 actor_type="moshpit", actor_id="moshpit")
    conn.commit()
    return {"outcome": outcome, **detail}


def _save(conn, pid, tid, uid, pr, review_id, comments: dict, blocking: list) -> None:
    """Insert the round's row, or update it when an earlier try left a partial one (review_id NULL). Replies and
    resolves are asked for again, so comments added by a retry are answered; answered ones are skipped by id."""
    conn.execute("INSERT INTO review_post (project_id, review_uid, task_id, pr, github_review_id, comments, blocking,"
                 " created_at) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(review_uid) DO UPDATE SET"
                 " github_review_id = excluded.github_review_id, comments = excluded.comments,"
                 " blocking = excluded.blocking, replied = 0, resolved = 0",
                 (pid, uid, tid, pr, review_id, json.dumps({str(k): v for k, v in comments.items()}),
                  json.dumps(blocking), db.now()))
    conn.commit()


def post_round(conn: sqlite3.Connection, data_dir, pid: str, tid: str, uid: str, review: dict, branch: str,
               host: forge.Forge | None) -> dict:
    """Save the review to a file, then post it from that file on the pull request of `branch`. With
    `review_posting: {enabled: false}` in integrations.yaml nothing is saved or sent; the round gets one audit entry."""
    try:
        if not config.review_posting_enabled(data_dir, pid):
            return _skip(conn, pid, tid, uid, "disabled", {})
    except Exception as e:  # ConfigError, or anything else the config read can raise: audited, never raised
        return _skip(conn, pid, tid, uid, "invalid_config", {"error": _err(e)})
    try:
        path = forge.save_review(data_dir, pid, tid, uid, review)
        if host is None:
            return _skip(conn, pid, tid, uid, "no_forge", {})
        prior = conn.execute("SELECT pr, github_review_id, comments FROM review_post WHERE review_uid = ?", (uid,)).fetchone()
        if prior and prior["github_review_id"] is not None:  # this round is on the PR already: never post it twice
            return {"outcome": "posted", "pr": prior["pr"]}
        pr = host.find_pr(branch)
        if pr is None:
            return _skip(conn, pid, tid, uid, "no_pr", {"branch": branch})
        if getattr(host, "resumable", False):
            # A host without an atomic review (GitLab) posts one comment at a time. Each is recorded when it exists,
            # so a retry of this round (same uid) continues with the missing ones.
            known = {int(k): v for k, v in json.loads(prior["comments"]).items()} if prior else {}

            def record(index: int, comment_id: int) -> None:
                known[index] = comment_id
                try:
                    _save(conn, pid, tid, uid, pr, None, known, [])
                except Exception:
                    pass  # still in `known`; the round's final record below tries again

            posted = host.post_review(pr, forge.load_review(path), done=dict(known), on_comment=record)  # type: ignore[call-arg]
        else:
            posted = host.post_review(pr, forge.load_review(path))
    except Exception as e:
        return _skip(conn, pid, tid, uid, "failed", {"error": _err(e)})
    # The review is on the PR now: whatever happens next, the round counts as posted and is never posted twice.
    comments = {str(k): v for k, v in posted["comments"].items()}
    findings = review.get("findings") or []
    blocking = [v for k, v in comments.items() if int(k) < len(findings) and findings[int(k)].get("severity") == "blocking"]
    try:
        _save(conn, pid, tid, uid, pr, posted["review_id"], comments, blocking)
        audit.record(conn, pid, "posted review", "task", tid,
                     {"review": uid, "pr": pr, "comments": len(comments),
                      "comment_ids_unknown": bool(posted.get("unknown_comments"))}, actor_type="moshpit", actor_id="moshpit")
        conn.commit()
    except Exception as e:
        return _skip(conn, pid, tid, uid, "failed", {"error": _err(e), "posted": True})
    out = {"outcome": "posted", "pr": pr}
    if review.get("verdict") == "approve":  # earlier rounds only: this approval's own comments stay open
        out["resolved"] = resolve_on_approve(conn, pid, tid, branch, host, exclude_uid=uid)["resolved"]
    return out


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


def _rows(conn, pid, tid, column):
    return conn.execute(f"SELECT * FROM review_post WHERE project_id = ? AND task_id = ? AND {column} = 0 ORDER BY rowid",
                        (pid, tid)).fetchall()


def sha_on_remote(repo: str | Path, sha: str) -> bool:
    """True when a remote-tracking branch contains the commit, so a link to it works on the host."""
    r = subprocess.run(["git", "-C", str(repo), "branch", "-r", "--contains", sha], capture_output=True, text=True,
                       env=git_env())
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
        for row in _rows(conn, pid, tid, "replied"):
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
        by_pr: dict[int, list[int]] = {}
        rows = [r for r in _rows(conn, pid, tid, "resolved") if r["review_uid"] != exclude_uid]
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
    except Exception as e:
        audit.record(conn, pid, "review resolve failed", "task", tid, {"error": _err(e)},
                     actor_type="moshpit", actor_id="moshpit")
        conn.commit()
    return {"resolved": n}
