"""What moshpit reads on GitHub before it merges a pull request, and the merge call itself.

Every call raises forge.ForgeError when the answer is not whole or not understood: the caller never gets a shorter
list, or a guessed value, in its place."""

import json
import re
import urllib.parse
from dataclasses import dataclass
from typing import Any

from moshpit.integrations import forge

# Outcomes of one check. Anything not listed below is "unknown".
_STATUS = {"success": "ok", "pending": "running", "failure": "failed", "error": "failed"}
_RESULT = {"success": "ok", "skipped": "ok", "neutral": "ok", "failure": "failed", "cancelled": "failed",
           "timed_out": "failed", "action_required": "failed", "startup_failure": "failed"}
_NOT_DONE = {"queued", "in_progress", "waiting", "requested", "pending"}


@dataclass(frozen=True)
class Pull:
    state: str  # "open" or "closed"
    draft: bool
    merged: bool
    base: str
    head: str
    merge_commit: str | None  # set only when merged


@dataclass(frozen=True)
class Review:
    id: int
    commit: str | None
    state: str
    body: str


@dataclass(frozen=True)
class Checks:
    entries: list[tuple[str, str]]  # (name, "ok" | "running" | "failed" | "unknown"): statuses, check runs and
    # suites that ended badly without a run
    suites_running: bool | None  # a check suite with runs is not done; None: the token may not read suites


def _need(ok: bool, what: str) -> None:
    if not ok:
        raise forge.ForgeError(f"GitHub's answer about {what} is not complete")


def _sha(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{40}", value) is not None


def _number(n: int) -> int:
    if type(n) is not int or n <= 0:
        raise forge.ForgeError("no pull request number")
    return n


def _commit(sha: str) -> str:
    if not _sha(sha):
        raise forge.ForgeError("no full commit id")
    return sha


class GitHubMerge(forge.GitHubPulls):
    def _gh(self, *argv: str, stdin: str | None = None, as_it_is: bool = False) -> Any:
        try:
            return super()._gh(*argv, stdin=stdin, as_it_is=as_it_is)
        except (forge.ForgeError, forge.Stopped):
            raise
        except Exception as e:  # noqa: BLE001 - a timeout or a missing gh: nobody knows if GitHub got the call
            raise forge.ForgeError(f"gh {argv[0]} did not answer: {type(e).__name__}") from None

    def _pages(self, endpoint: str) -> list:
        pages = self._gh("api", f"repos/{self.repo}/{endpoint}?per_page=100", "--paginate", "--slurp")
        _need(isinstance(pages, list) and bool(pages), "a list")
        return pages

    def _all(self, endpoint: str, key: str) -> list[dict]:
        """Every item of a list that says how long it is."""
        items, total = [], 0
        for page in self._pages(endpoint):
            _need(isinstance(page, dict) and isinstance(page.get(key), list)
                  and type(page.get("total_count")) is int, "a list")
            items += page[key]
            total = max(total, page["total_count"])
        _need(all(isinstance(x, dict) and type(x.get("id")) is int for x in items), "a list")
        _need(len({x["id"] for x in items}) >= total, "a list")  # one item twice can hide another
        return items

    def pull(self, number: int) -> Pull:
        got = self._gh("api", f"repos/{self.repo}/pulls/{_number(number)}")
        what = "the pull request"
        _need(isinstance(got, dict) and isinstance(got.get("head"), dict) and isinstance(got.get("base"), dict), what)
        state, draft, merged = got.get("state"), got.get("draft"), got.get("merged")
        head, base = got["head"].get("sha"), got["base"].get("ref")
        _need(state in ("open", "closed") and type(draft) is bool and type(merged) is bool, what)
        _need(_sha(head) and isinstance(base, str) and bool(base), what)
        commit = got.get("merge_commit_sha") if merged else None  # before the merge it names a trial commit
        _need(not merged or _sha(commit), what)
        return Pull(state, draft, merged, base, head, commit)

    def pull_of(self, branch: str, base: str) -> int | None:
        """The newest pull request from `branch` of this repository into `base`, open or not."""
        head = urllib.parse.quote(f"{self.repo.split('/')[0]}:{branch}", safe="")
        rows = self._gh("api", f"repos/{self.repo}/pulls?head={head}&base={urllib.parse.quote(base, safe='')}"
                               "&state=all&per_page=100")
        _need(isinstance(rows, list) and all(isinstance(r, dict) and type(r.get("number")) is int for r in rows),
              "the pull requests")
        return max((r["number"] for r in rows), default=None)

    def reviews(self, number: int) -> list[Review]:
        out = []
        for page in self._pages(f"pulls/{_number(number)}/reviews"):
            _need(isinstance(page, list), "the reviews")
            for r in page:
                _need(isinstance(r, dict) and type(r.get("id")) is int and isinstance(r.get("state"), str),
                      "the reviews")
                out.append(Review(r["id"], r.get("commit_id"), r["state"], r.get("body") or ""))
        return out

    def branch_head(self, name: str) -> str:
        got = self._gh("api", f"repos/{self.repo}/git/ref/heads/{name}")
        _need(isinstance(got, dict) and isinstance(got.get("object"), dict)
              and got.get("ref") == f"refs/heads/{name}" and _sha(got["object"].get("sha")), "a branch")
        return got["object"]["sha"]

    def checks(self, sha: str) -> Checks:
        at = f"commits/{_commit(sha)}"
        entries = []
        for s in self._all(f"{at}/status", "statuses"):
            _need(isinstance(s.get("context"), str) and isinstance(s.get("state"), str), "a status")
            entries.append((s["context"], _STATUS.get(s["state"], "unknown")))
        for r in self._all(f"{at}/check-runs", "check_runs"):
            _need(isinstance(r.get("name"), str) and isinstance(r.get("status"), str), "a check")
            if r["status"] == "completed":
                outcome = _RESULT.get(r.get("conclusion") or "", "unknown")
            else:
                outcome = "running" if r["status"] in _NOT_DONE else "unknown"
            entries.append((r["name"], outcome))
        running, failed = self._suites(at)
        return Checks(entries + failed, running)

    def _suites(self, at: str) -> tuple[bool | None, list[tuple[str, str]]]:
        """(a suite with runs is not done, the suites that ended badly without a run). A workflow that could not start
        has such a suite and no check run."""
        try:
            suites = self._all(f"{at}/check-suites", "check_suites")
        except forge.ForgeError as e:
            if e.status in (403, 404) and not e.rate_limited:  # a limit passes; wait for it
                return None, []
            raise
        _need(all(type(s.get("latest_check_runs_count")) is int for s in suites), "a check suite")
        failed = []
        for s in suites:
            outcome = _RESULT.get(s.get("conclusion") or "", "unknown")
            if s["latest_check_runs_count"] == 0 and s.get("status") == "completed" and outcome != "ok":
                app = s.get("app")
                name = app.get("slug") if isinstance(app, dict) else None
                failed.append((name if isinstance(name, str) else "check suite", outcome))
        running = any(s["latest_check_runs_count"] > 0 and s.get("status") != "completed" for s in suites)
        return running, failed

    def merge(self, number: int, sha: str) -> str:
        """Merge the pull request as a merge commit, only while its head is `sha`. Returns the merge commit."""
        got = self._gh("api", f"repos/{self.repo}/pulls/{_number(number)}/merge", "--method", "PUT", "--input", "-",
                       stdin=json.dumps({"sha": _commit(sha), "merge_method": "merge"}))
        _need(isinstance(got, dict) and got.get("merged") is True and _sha(got.get("sha")), "the merge")
        return got["sha"]
