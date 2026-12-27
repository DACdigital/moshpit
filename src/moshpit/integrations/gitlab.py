"""GitLab implementation of the Forge interface, through the `glab` CLI.

A merge request has no atomic review, so a round is several calls: one discussion per inline finding, then one
note with the verdict, the summary and the findings that could not be placed on a line. Each discussion is
reported to `on_comment` as soon as it exists, so a retry (`done`) posts only what is still missing.
A discussion that GitLab rejects (HTTP status 400 or 422 as glab prints it, for example a position outside the diff)
moves its finding to the note; any other error, or an error whose status cannot be read, stops the round so that a
retry can continue. The note ends with a hidden marker, so a retry finds a note that exists and does not post another.
"""

import json
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote

from moshpit.integrations.forge import (ForgeError, Runner, clean, context_old_lines, default_runner, diff_lines, http_status,
                                        ends_with_marker, marker, neutralise, review_body, run_tool, split_findings)

_MR = "projects/:id/merge_requests"
_REJECTED = (400, 422)
_JSON = ["-H", "Content-Type: application/json"]  # without it GitLab reads a nested `position` as form data


def _listed_in(summary: str, finding: dict, root: str | Path | None) -> bool:
    """Whether the summary note lists the finding under "Other findings"."""
    line = review_body({}, [finding], root).split("Other findings:\n", 1)[-1]
    return neutralise(line) in summary  # the note on the host went through it


class GitLab:
    def __init__(self, runner: Runner = default_runner, cwd: str | Path | None = None, *, repo: str | None = None,
                 host: str | None = None, token: str | None = None, data_dir: Path | str | None = None):
        """`repo` (owner/name) and `host` come from the forge section. `cwd` is the clone, used only to show finding
        paths relative to it: glab never runs there (a clone's git config is written by the agent)."""
        self.run, self.cwd, self.repo, self.host, self.token, self.data_dir = runner, cwd, repo, host, token, data_dir

    def _glab(self, endpoint: str, method: str | None = None, body: dict | None = None, paginate: bool = False):
        if not self.repo or not self.host:
            raise ForgeError("no repository configured for this project")
        # `:id` would be filled in by glab from the clone's remote; the project path and host are given instead
        argv = ["glab", "api", endpoint.replace(":id", quote(self.repo, safe="")), "--hostname", self.host]
        if method:
            argv += ["--method", method]
        if paginate:
            argv.append("--paginate")
        if body is not None:
            argv += [*_JSON, "--input", "-"]
        r = run_tool(self.run, "glab", argv[1:], stdin=json.dumps(body) if body is not None else None,
                     token=self.token, data_dir=self.data_dir)
        if r.returncode != 0:
            raise ForgeError(f"glab api failed: {clean(r.stderr or r.stdout)[:300]}", http_status(f"{r.stderr}\n{r.stdout}"))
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
        if paginate and not out:  # an empty answer does not say that the list is empty
            raise ForgeError("glab api gave no list")
        if not paginate:
            return out[0] if out else {}
        items: list[dict] = []
        for page in out:
            items += [x for x in (page if isinstance(page, list) else [page]) if isinstance(x, dict)]
        return items

    def find_pr(self, branch: str) -> int | None:
        rows = self._glab(f"{_MR}?source_branch={quote(branch, safe='')}&state=opened&per_page=1")
        return int(rows[0]["iid"]) if rows else None

    def _positions(self, pr: int) -> tuple[dict | None, dict[str, str], dict[str, set[int]] | None, dict[str, dict[int, int]]]:
        """(the shas of the latest MR version, new path -> old path, new-side lines of the diff, path -> {new line: old
        line} of the unchanged lines), or Nones when the MR cannot be read: then every finding goes in the note."""
        try:
            versions = self._glab(f"{_MR}/{pr}/versions")
            v = versions[0]
            shas = {"base_sha": v["base_commit_sha"], "start_sha": v["start_commit_sha"], "head_sha": v["head_commit_sha"]}
            files = self._glab(f"{_MR}/{pr}/diffs", paginate=True)
        except (ForgeError, KeyError, IndexError, TypeError):
            return None, {}, None, {}
        old = {f["new_path"]: f.get("old_path") or f["new_path"] for f in files if f.get("new_path")}
        patches = [{"filename": f.get("new_path"), "patch": f.get("diff")} for f in files]
        return shas, old, diff_lines(patches), context_old_lines(patches)

    def find_posted(self, pr: int, review: dict, uid: str, known: dict[int, int]) -> dict | None:
        """The summary note of round `uid`, when the MR has it (its body ends with the marker): looked for in the notes
        and in the single-note discussions, all pages. A note of a diff discussion is not the summary, even though its
        body ends with the marker too. Its discussions are the ones an earlier try recorded (`known`), plus the ones
        found on the MR by their text and line, so a round whose row writes all failed still knows its threads."""
        discussions = self._discussions(pr)
        singles = [n for d in discussions if d.get("individual_note") for n in d.get("notes") or []]
        for notes in (self._glab(f"{_MR}/{pr}/notes", paginate=True), singles):
            for n in notes:
                if not n.get("position") and ends_with_marker(n.get("body"), uid) and n.get("id") is not None:
                    return {"review_id": n["id"], **self._rebuilt(review, discussions, known, uid, n["body"])}
        return None

    def _rebuilt(self, review: dict, discussions: list[dict], known: dict[int, int], uid: str, summary: str) -> dict:
        """`known` plus, for each finding that could be a discussion and is not in it, the discussion whose first note is
        the finding's text followed by this round's marker. A finding GitLab rejected is listed in the summary note
        and has no discussion: it is not missing. A discussion of an older version has no marker and is not guessed:
        `unknown_comments` says some ids could not be found."""
        ids = dict(known)
        findings = review.get("findings") or []
        candidates = split_findings(review, self.cwd)[0]
        moved: set[int] = set()
        for c in candidates:
            if c["index"] in ids:
                continue
            want = neutralise(f"{c['body']}\n\n{marker(uid)}")
            for d in discussions:
                first = self._first(d)
                line = (first.get("position") or {}).get("new_line")
                if (first.get("id") is not None and first["id"] not in ids.values() and (first.get("body") or "").rstrip() == want
                        and line is not None and line == c["line"]):
                    ids[c["index"]] = first["id"]
                    break
            else:
                if _listed_in(summary, findings[c["index"]], self.cwd):
                    moved.add(c["index"])
        out: dict = {"comments": ids}
        if any(c["index"] not in ids and c["index"] not in moved for c in candidates):
            out["unknown_comments"] = True
        return out

    def post_review(self, pr: int, review: dict, uid: str | None = None, done: dict[int, int] | None = None,
                    on_comment: Callable[[int, int], None] | None = None) -> dict:
        """Post the round. `done`: finding index -> note id of discussions an earlier try already posted; they are
        not posted again. Returns {review_id: id of the summary note, comments: {finding index: note id}}."""
        comments: dict[int, int] = dict(done or {})
        shas, old_paths, diff, context = self._positions(pr)
        inline, rest = split_findings(review, self.cwd, diff if shas else {})
        findings = review.get("findings") or []
        rest = [f for f in rest if not any(f is findings[i] for i in comments if i < len(findings))]
        for c in inline:
            if c["index"] in comments:
                continue
            assert shas is not None  # inline is empty without shas
            position = {"position_type": "text", **shas, "old_path": old_paths.get(c["path"], c["path"]),
                        "new_path": c["path"], "new_line": c["line"]}
            old_line = context.get(c["path"], {}).get(c["line"])
            if old_line is not None:  # an unchanged line: GitLab wants its number on both sides
                position["old_line"] = old_line
            try:
                d = self._glab(f"{_MR}/{pr}/discussions", "POST", {"body": f"{c['body']}\n\n{marker(uid)}" if uid else c["body"], "position": position})
            except ForgeError as e:
                if e.status not in _REJECTED:
                    raise  # a transient failure: stop here, a retry posts the rest
                rest.append(findings[c["index"]])  # GitLab did not accept the position
                continue
            comments[c["index"]] = d["notes"][0]["id"]
            if on_comment:
                on_comment(c["index"], comments[c["index"]])
        note = self._glab(f"{_MR}/{pr}/notes", "POST", {"body": review_body(review, rest, self.cwd, uid)})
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
