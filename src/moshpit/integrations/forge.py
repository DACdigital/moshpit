"""Post a review round on a pull request.

`Forge` is the small interface a git host must offer; `GitHub` implements it by shelling out to `gh`.
Another host (GitLab) adds one more class. The runner that calls `gh` and the host check are injected, so tests
never touch the network.

The same account cannot approve its own pull request, so the verdict is written in the review body and the
GitHub review event is always COMMENT. Review text is saved to a file when it arrives and posted from that file.
Text is scrubbed of AI attribution and home paths before it leaves.
"""

import json
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from moshpit import privacy
from moshpit.flow.hygiene import ATTRIBUTION

Runner = Callable[..., subprocess.CompletedProcess]

VERDICTS = {"approve": "approved", "changes": "changes requested"}


class ForgeError(Exception):
    pass


class Forge(Protocol):
    def find_pr(self, branch: str) -> int | None: ...
    def post_review(self, pr: int, review: dict) -> dict:
        """Returns {"review_id": int, "comments": {finding index: comment id}}."""
        ...
    def reply(self, pr: int, comment_id: int, body: str) -> None: ...
    def resolve_threads(self, pr: int, comment_ids: list[int]) -> int:
        """Resolve the open threads that start with one of the comments. Returns how many were resolved."""
        ...


# text ------------------------------------------------------------------------------------------------------------

def clean(text: str | None) -> str:
    """Drop attribution lines and replace home paths. Nothing else about the text changes."""
    lines = [ln for ln in (text or "").splitlines() if not ATTRIBUTION.search(ln)]
    return privacy.scrub_paths(re.sub(r"/home/[A-Za-z_][\w.-]*/", "~/", "\n".join(lines))).strip()


def _located(f: dict) -> bool:
    return bool(f.get("file")) and isinstance(f.get("line"), int) and f["line"] > 0


def _label(f: dict) -> str:
    return "**Blocking.**" if f.get("severity") == "blocking" else "**Advisory.**"


def review_body(review: dict) -> str:
    out = [f"Verdict: {VERDICTS.get(review.get('verdict', ''), 'comment')}", "", clean(review.get("summary"))]
    general = [f for f in review.get("findings") or [] if not _located(f)]
    if general:
        out += ["", "Other findings:"] + [f"- {_label(f)} {clean(f.get('text'))}" for f in general]
    return "\n".join(out).strip()


def inline_comments(review: dict) -> list[dict]:
    """One comment per finding that names a file and a line. `index` is the finding's place in the review."""
    return [{"index": i, "path": str(f["file"]).removeprefix("./"), "line": f["line"], "side": "RIGHT",
             "body": f"{_label(f)} {clean(f.get('text'))}"}
            for i, f in enumerate(review.get("findings") or []) if _located(f)]


# the saved file --------------------------------------------------------------------------------------------------

def review_path(data_dir: Path | str, project_id: str, task_id: str, uid: str) -> Path:
    return Path(data_dir) / "reviews" / project_id / task_id / f"{uid}.json"


def save_review(data_dir: Path | str, project_id: str, task_id: str, uid: str, review: dict) -> Path:
    p = review_path(data_dir, project_id, task_id, uid)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(review, indent=2, ensure_ascii=False))
    return p


def load_review(path: Path | str) -> dict:
    return json.loads(Path(path).read_text())


# GitHub ----------------------------------------------------------------------------------------------------------

def default_runner(argv, stdin=None, cwd=None):
    return subprocess.run(argv, input=stdin, capture_output=True, text=True, cwd=cwd, timeout=60)


_THREADS = ("query($owner:String!,$name:String!,$pr:Int!){repository(owner:$owner,name:$name){pullRequest(number:$pr)"
            "{reviewThreads(first:100){nodes{id isResolved comments(first:1){nodes{databaseId}}}}}}}")
_RESOLVE = "mutation($id:ID!){resolveReviewThread(input:{threadId:$id}){thread{id}}}"


class GitHub:
    def __init__(self, runner: Runner = default_runner, cwd: str | Path | None = None):
        self.run, self.cwd = runner, cwd

    def _gh(self, *argv: str, stdin: str | None = None):
        r = self.run(["gh", *argv], stdin=stdin, cwd=self.cwd)
        if r.returncode != 0:
            raise ForgeError(f"gh {argv[0]} failed: {(r.stderr or r.stdout or '').strip()[:300]}")
        try:
            return json.loads(r.stdout) if r.stdout.strip() else {}
        except ValueError as e:
            raise ForgeError(f"gh {argv[0]} gave no JSON: {e}")

    def find_pr(self, branch: str) -> int | None:
        rows = self._gh("pr", "list", "--head", branch, "--state", "open", "--json", "number", "--limit", "1")
        return int(rows[0]["number"]) if rows else None

    def post_review(self, pr: int, review: dict) -> dict:
        cs = inline_comments(review)
        payload = {"event": "COMMENT", "body": review_body(review),
                   "comments": [{k: c[k] for k in ("path", "line", "side", "body")} for c in cs]}
        base = f"repos/{{owner}}/{{repo}}/pulls/{pr}/reviews"
        rid = self._gh("api", base, "--method", "POST", "--input", "-", stdin=json.dumps(payload))["id"]
        ids: dict[int, int] = {}
        if cs:
            posted = self._gh("api", f"{base}/{rid}/comments")
            for c in cs:  # match by file and line; two findings on one line take the posted ones in order
                for p in posted:
                    if p["id"] not in ids.values() and p.get("path") == c["path"] and p.get("line") == c["line"]:
                        ids[c["index"]] = p["id"]
                        break
        return {"review_id": rid, "comments": ids}

    def reply(self, pr: int, comment_id: int, body: str) -> None:
        self._gh("api", f"repos/{{owner}}/{{repo}}/pulls/{pr}/comments/{comment_id}/replies", "--method", "POST",
                 "--input", "-", stdin=json.dumps({"body": clean(body)}))

    def resolve_threads(self, pr: int, comment_ids: list[int]) -> int:
        data = self._gh("api", "graphql", "-F", "owner={owner}", "-F", "name={repo}", "-F", f"pr={pr}",
                        "-f", f"query={_THREADS}")
        nodes = data["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
        n = 0
        for t in nodes:
            first = (t["comments"]["nodes"] or [{}])[0].get("databaseId")
            if not t["isResolved"] and first in comment_ids:
                self._gh("api", "graphql", "-f", f"query={_RESOLVE}", "-f", f"id={t['id']}")
                n += 1
        return n


def _github_url(url: str) -> bool:
    return bool(re.match(r"^(git@github\.com:|(https?|ssh|git)://([^@/]+@)?github\.com[/:])", url.strip()))


def for_remote(url: str, runner: Runner = default_runner, cwd: str | Path | None = None,
               is_github: Callable[[str], bool] = _github_url) -> Forge | None:
    """The forge for an origin URL, or None when the host is not supported (then nothing is posted)."""
    return GitHub(runner, cwd) if url and is_github(url) else None
