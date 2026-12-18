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
from moshpit.integrations import forge
from moshpit.privacy import git_env


def origin_url(repo: str | Path) -> str:
    r = subprocess.run(["git", "-C", str(repo), "remote", "get-url", "origin"], capture_output=True, text=True,
                       env=git_env())
    return r.stdout.strip() if r.returncode == 0 else ""


def _skip(conn, pid, tid, uid, outcome: str, detail: dict) -> dict:
    audit.record(conn, pid, "review not posted", "task", tid, {"review": uid, "outcome": outcome, **detail},
                 actor_type="moshpit", actor_id="moshpit")
    conn.commit()
    return {"outcome": outcome, **detail}


def post_round(conn: sqlite3.Connection, data_dir, pid: str, tid: str, uid: str, review: dict, branch: str,
               host: forge.Forge | None) -> dict:
    """Save the review to a file, then post it from that file on the pull request of `branch`."""
    try:
        path = forge.save_review(data_dir, pid, tid, uid, review)
        if host is None:
            return _skip(conn, pid, tid, uid, "no_forge", {})
        pr = host.find_pr(branch)
        if pr is None:
            return _skip(conn, pid, tid, uid, "no_pr", {"branch": branch})
        posted = host.post_review(pr, forge.load_review(path))
        conn.execute("INSERT INTO review_post (project_id, review_uid, task_id, pr, github_review_id, comments, created_at)"
                     " VALUES (?,?,?,?,?,?,?)", (pid, uid, tid, pr, posted["review_id"],
                                                  json.dumps({str(k): v for k, v in posted["comments"].items()}),
                                                  db.now()))
        audit.record(conn, pid, "posted review", "task", tid, {"review": uid, "pr": pr, "comments": len(posted["comments"])},
                     actor_type="moshpit", actor_id="moshpit")
        conn.commit()
        out = {"outcome": "posted", "pr": pr}
        if review.get("verdict") == "approve":
            out["resolved"] = resolve_on_approve(conn, pid, tid, branch, host)["resolved"]
        return out
    except Exception as e:
        return _skip(conn, pid, tid, uid, "failed", {"error": f"{type(e).__name__}: {e}"[:300]})


def _rows(conn, pid, tid, column):
    return conn.execute(f"SELECT * FROM review_post WHERE project_id = ? AND task_id = ? AND {column} = 0 ORDER BY rowid",
                        (pid, tid)).fetchall()


def reply_fixed(conn: sqlite3.Connection, pid: str, tid: str, sha: str, branch: str,
                host: forge.Forge | None) -> dict:
    """Reply on each comment of the posted rounds that has not had a reply yet."""
    n = 0
    try:
        if host is None:
            return {"replied": 0}
        for row in _rows(conn, pid, tid, "replied"):
            for cid in json.loads(row["comments"]).values():
                host.reply(row["pr"], cid, f"Fixed in {sha}. A new review follows.")
                n += 1
            conn.execute("UPDATE review_post SET replied = 1 WHERE review_uid = ?", (row["review_uid"],))
            conn.commit()
        if n:
            audit.record(conn, pid, "replied to review comments", "task", tid, {"count": n, "commit": sha},
                         actor_type="moshpit", actor_id="moshpit")
            conn.commit()
    except Exception as e:
        audit.record(conn, pid, "review reply failed", "task", tid, {"error": f"{type(e).__name__}: {e}"[:300]},
                     actor_type="moshpit", actor_id="moshpit")
        conn.commit()
    return {"replied": n}


def resolve_on_approve(conn: sqlite3.Connection, pid: str, tid: str, branch: str, host: forge.Forge | None) -> dict:
    """Resolve every thread of the task's posted rounds that is still open."""
    n = 0
    try:
        if host is None:
            return {"resolved": 0}
        by_pr: dict[int, list[int]] = {}
        rows = _rows(conn, pid, tid, "resolved")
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
        audit.record(conn, pid, "review resolve failed", "task", tid, {"error": f"{type(e).__name__}: {e}"[:300]},
                     actor_type="moshpit", actor_id="moshpit")
        conn.commit()
    return {"resolved": n}
