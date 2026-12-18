"""GitLab implementation of the Forge interface, through the `glab` CLI.

A merge request has no atomic review, so a round is several calls: one discussion per inline finding, then one
note with the verdict, the summary and the findings that could not be placed on a line. Each discussion is
reported to `on_comment` as soon as it exists, so a retry (`done`) posts only what is still missing.
A discussion that GitLab rejects (HTTP 400 or 422, for example a position outside the diff) moves its finding to
the note; any other error stops the round so that a retry can continue.
"""

import json
import re
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote

from moshpit.integrations.forge import ForgeError, Runner, clean, default_runner, diff_lines, review_body, split_findings

_MR = "projects/:id/merge_requests"
_REJECTED = re.compile(r"\b(400|422)\b")


class GitLab:
    resumable = True  # post_review takes `done` and `on_comment`

    def __init__(self, runner: Runner = default_runner, cwd: str | Path | None = None):
        self.run, self.cwd = runner, cwd

    def _glab(self, endpoint: str, method: str | None = None, body: dict | None = None, paginate: bool = False):
        argv = ["glab", "api", endpoint]
        if method:
            argv += ["--method", method]
        if paginate:
            argv.append("--paginate")
        if body is not None:
            argv += ["--input", "-"]
        r = self.run(argv, stdin=json.dumps(body) if body is not None else None, cwd=self.cwd)
        if r.returncode != 0:
            raise ForgeError(f"glab api failed: {clean(r.stderr or r.stdout)[:300]}")
        text = r.stdout.strip()
        out: list = []
        try:
            dec, i = json.JSONDecoder(), 0
            while i < len(text):  # --paginate prints the pages one after the other
                val, i = dec.raw_decode(text, i)
                out.append(val)
                while i < len(text) and text[i].isspace():
                    i += 1
        except ValueError as e:
            raise ForgeError(f"glab api gave no JSON: {e}")
        if not paginate:
            return out[0] if out else {}
        items: list[dict] = []
        for page in out:
            items += [x for x in (page if isinstance(page, list) else [page]) if isinstance(x, dict)]
        return items

    def find_pr(self, branch: str) -> int | None:
        rows = self._glab(f"{_MR}?source_branch={quote(branch, safe='')}&state=opened&per_page=1")
        return int(rows[0]["iid"]) if rows else None

    def _positions(self, pr: int) -> tuple[dict | None, dict[str, str], dict[str, set[int]] | None]:
        """(the shas of the latest MR version, new path -> old path, new-side lines of the diff), or Nones when the
        MR cannot be read: then every finding goes in the note."""
        try:
            versions = self._glab(f"{_MR}/{pr}/versions")
            v = versions[0]
            shas = {"base_sha": v["base_commit_sha"], "start_sha": v["start_commit_sha"], "head_sha": v["head_commit_sha"]}
            files = self._glab(f"{_MR}/{pr}/diffs", paginate=True)
        except (ForgeError, KeyError, IndexError, TypeError):
            return None, {}, None
        old = {f["new_path"]: f.get("old_path") or f["new_path"] for f in files if f.get("new_path")}
        return shas, old, diff_lines([{"filename": f.get("new_path"), "patch": f.get("diff")} for f in files])

    def post_review(self, pr: int, review: dict, done: dict[int, int] | None = None,
                    on_comment: Callable[[int, int], None] | None = None) -> dict:
        """Post the round. `done`: finding index -> note id of discussions an earlier try already posted; they are
        not posted again. Returns {review_id: id of the summary note, comments: {finding index: note id}}."""
        comments: dict[int, int] = dict(done or {})
        shas, old_paths, diff = self._positions(pr)
        inline, rest = split_findings(review, self.cwd, diff if shas else {})
        findings = review.get("findings") or []
        rest = [f for f in rest if not any(f is findings[i] for i in comments if i < len(findings))]
        for c in inline:
            if c["index"] in comments:
                continue
            assert shas is not None  # inline is empty without shas
            position = {"position_type": "text", **shas, "old_path": old_paths.get(c["path"], c["path"]),
                        "new_path": c["path"], "new_line": c["line"]}
            try:
                d = self._glab(f"{_MR}/{pr}/discussions", "POST", {"body": c["body"], "position": position})
            except ForgeError as e:
                if not _REJECTED.search(str(e)):
                    raise  # a transient failure: stop here, a retry posts the rest
                rest.append(findings[c["index"]])  # GitLab did not accept the position
                continue
            comments[c["index"]] = d["notes"][0]["id"]
            if on_comment:
                on_comment(c["index"], comments[c["index"]])
        note = self._glab(f"{_MR}/{pr}/notes", "POST", {"body": review_body(review, rest, self.cwd)})
        return {"review_id": note["id"], "comments": comments}

    def _discussions(self, pr: int) -> list[dict]:
        return self._glab(f"{_MR}/{pr}/discussions", paginate=True)

    @staticmethod
    def _first(d: dict) -> dict:
        return (d.get("notes") or [{}])[0]

    def reply(self, pr: int, comment_id: int, body: str) -> None:
        for d in self._discussions(pr):
            if self._first(d).get("id") == comment_id:
                self._glab(f"{_MR}/{pr}/discussions/{d['id']}/notes", "POST", {"body": clean(body)})
                return
        raise ForgeError("discussion of the comment not found")

    def resolve_threads(self, pr: int, comment_ids: list[int]) -> int:
        n = 0
        for d in self._discussions(pr):
            first = self._first(d)
            if first.get("id") in comment_ids and first.get("resolvable") and not first.get("resolved"):
                self._glab(f"{_MR}/{pr}/discussions/{d['id']}", "PUT", {"resolved": True})
                n += 1
        return n
