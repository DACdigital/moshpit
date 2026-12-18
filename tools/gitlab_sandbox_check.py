"""Manual check of the GitLab review posting against a real merge request. A person runs it, never a test or CI.

It uses the same GitLab code as the review flow, through `glab`, on a throwaway merge request:
  1. post a round: two findings on lines of the diff and one finding in the note
  2. post the same round again: nothing new may appear (the hidden marker is found, so no second post)
  3. a fix round: a reply "Fixed in <sha>" on both threads
  4. an approving round: the open threads of round 1 are resolved, the approval's own thread stays open
Each step prints one PASS or FAIL line. Tokens, home paths and note bodies are never printed.

Run: uv run python tools/gitlab_sandbox_check.py --host <gitlab host> --project-id <id> --mr-iid <iid>
All three are required. `glab` must be logged in to that host. The merge request must change at least one file
(one added line, and an unchanged line when the diff has one, get the comments; with no added line the check stops at setup). Use a sandbox project: the script writes notes and resolves threads.
"""

import argparse
import re
import secrets
import sys
from collections.abc import Callable

from moshpit.integrations import forge
from moshpit.integrations.forge import Runner
from moshpit.integrations.gitlab import GitLab

_HOST = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:\d+)?$")  # a host name, no scheme and no path


def scoped(runner: Runner, host: str, project_id: str) -> Runner:
    """Send every glab call to `host` and to the given project (the code addresses it as `projects/:id`)."""
    def run(argv, stdin=None, cwd=None):
        argv = list(argv)
        argv[2] = argv[2].replace("projects/:id/", f"projects/{project_id}/", 1)
        return runner([*argv[:3], "--hostname", host, *argv[3:]], stdin=stdin, cwd=cwd)
    return run


def _notes(g: GitLab, pr: int) -> list[dict]:
    return g._glab(f"projects/:id/merge_requests/{pr}/notes", paginate=True)


def _pick(g: GitLab, pr: int) -> dict | None:
    """From the first file of the merge request that has an added line, preferring one that also has an unchanged
    (context) line: one added line, one context line (None for a new file, which has none) and, when the diff has one,
    the old-side number of a removed line. None when no file has an added line. A removed line has no new-side
    number, so the poster never comments on it: it is only reported."""
    best = None
    for f in g._glab(f"projects/:id/merge_requests/{pr}/diffs", paginate=True):
        patch = f.get("diff") or ""
        lines = list(forge._patch_lines(patch))
        added = [n for n, old in lines if old is None]
        context = [n for n, old in lines if old is not None]
        if not added:
            continue
        found = {"path": f.get("new_path"), "added": added[0], "context": context[0] if context else None,
                 "removed": _removed_old_line(patch)}
        if context:
            return found
        best = best or found
    return best


def _removed_old_line(patch: str) -> int | None:
    """The old-side number of the first removed line. Only the first character of a line decides, and only after a hunk
    header, so a removed line whose text starts with "--" counts. Added lines have no old number."""
    old: int | None = None
    for ln in patch.splitlines():
        m = re.match(r"@@ -(\d+)(?:,\d+)? \+\d+", ln)
        if m:
            old = int(m.group(1))
        elif old is None or ln.startswith(("\\", "+")):
            continue
        elif ln.startswith("-"):
            return old
        else:
            old += 1
    return None


def _round(verdict: str, summary: str, path: str, lines: list[int], extra_body: bool) -> dict:
    findings: list[dict] = [{"severity": "blocking" if verdict == "changes" else "advisory", "file": path, "line": ln,
                 "text": f"Sandbox check finding {i + 1}."} for i, ln in enumerate(lines)]
    if extra_body:
        findings.append({"severity": "advisory", "file": None, "line": None, "text": "Sandbox check finding for the note."})
    return {"verdict": verdict, "summary": summary, "findings": findings}


def _post_once(g: GitLab, pr: int, review: dict, uid: str) -> dict:
    """What post_round does on the host side: adopt the round when its marker is on the MR, else post it."""
    found = g.find_posted(pr, review, uid, {})
    return found if found is not None else g.post_review(pr, review, uid)


def run_checks(g: GitLab, pr: int, say: Callable[[str], None] = print, sha: str | None = None) -> bool:
    """The four steps. Returns True when every step passed. Output: one line per step, counts only. Step 4 resolves
    the threads of round 1 by their ids, as the review flow does, and checks the approval's own thread stays open; the
    flow's `exclude_uid` rule itself (resolve_on_approve) is covered by the unit tests, not here."""
    ok = True
    state: dict = {}

    def step(n: int, name: str, fn: Callable[[], str]) -> None:
        nonlocal ok
        try:
            detail = fn()
            say(f"PASS step {n} {name}" + (f" ({detail})" if detail else ""))
        except Exception as e:  # only the kind of error and its HTTP status are printed, never its text
            ok = False
            status = getattr(e, "status", None)
            say(f"FAIL step {n} {name} ({type(e).__name__}{f', HTTP {status}' if status else ''})")

    uid1, uid2 = f"sandbox-{secrets.token_hex(4)}", f"sandbox-{secrets.token_hex(4)}"
    picked = _pick(g, pr)
    if picked is None:
        say("FAIL setup the merge request diff has no added line to comment on")
        return False
    path, added, context = picked["path"], picked["added"], picked["context"]
    removed = f"old line {picked['removed']} removed (reported, not commented)" if picked["removed"] else "no removed line"
    targets = [added] if context is None else [added, context]
    count = len(targets)
    round1 = _round("changes", "Sandbox check, round 1.", path, targets, extra_body=True)
    kinds = f"new line {added} added" + (f", new line {context} context" if context is not None
                                         else " (no unchanged line in the diff: only an added line)")

    def step1() -> str:
        posted = _post_once(g, pr, round1, uid1)
        state["r1"] = posted
        if len(posted["comments"]) != count:
            raise AssertionError(f"expected {count} inline discussions")
        if not any(forge.marker(uid1) in (n.get("body") or "") for n in _notes(g, pr)):
            raise AssertionError("summary note not found")
        return (f"{len(posted['comments'])} inline findings: {kinds}; {removed}; "
                f"1 in the note")

    def step2() -> str:
        before = len(_notes(g, pr))
        again = _post_once(g, pr, round1, uid1)
        after = len(_notes(g, pr))
        if after != before or again["review_id"] != state["r1"]["review_id"]:
            raise AssertionError("the round appeared twice")
        return f"notes before {before}, after {after}"

    def step3() -> str:
        text = f"Fixed in {sha or 'the next push'}."
        for cid in state["r1"]["comments"].values():
            g.reply(pr, cid, text)
        threads = {d["notes"][0]["id"]: d for d in g._discussions(pr) if d.get("notes")}
        got = sum(1 for cid in state["r1"]["comments"].values() if len(threads.get(cid, {}).get("notes", [])) >= 2)
        if got != count:
            raise AssertionError("a reply is missing")
        return f"{count} replies"

    def step4() -> str:
        round2 = _round("approve", "Sandbox check, approval.", path, [added], extra_body=False)
        own = _post_once(g, pr, round2, uid2)
        if not own["comments"]:
            raise AssertionError("the approval's finding is not a discussion, so its own thread cannot be checked")
        n = g.resolve_threads(pr, list(state["r1"]["comments"].values()))
        threads = {d["notes"][0]["id"]: d["notes"][0] for d in g._discussions(pr) if d.get("notes")}
        resolved = sum(1 for cid in state["r1"]["comments"].values() if threads.get(cid, {}).get("resolved"))
        own_open = all(not threads.get(cid, {}).get("resolved") for cid in own["comments"].values())
        if n != count or resolved != count or not own_open:
            raise AssertionError("resolve did not match")
        return f"{resolved} resolved, the approval's own thread open"

    for n, name, fn in ((1, "post a round", step1), (2, "post it again", step2), (3, "fix reply", step3),
                        (4, "approval resolves", step4)):
        step(n, name, fn)
        if not ok:
            break
    return ok


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Real-GitLab check of the review posting. Run by a person, on a sandbox MR.")
    p.add_argument("--host", required=True, help="GitLab host name, for example gitlab.example.com (no scheme)")
    p.add_argument("--project-id", required=True, help="numeric id of the sandbox project")
    p.add_argument("--mr-iid", required=True, type=int, help="iid of the sandbox merge request")
    p.add_argument("--sha", help="commit named in the fix reply (default: 'the next push')")
    a = p.parse_args(argv)
    if not _HOST.match(a.host):
        p.error("--host must be a host name without scheme or path")
    if not re.fullmatch(r"\d+", a.project_id):
        p.error("--project-id must be the numeric project id")
    if a.mr_iid < 1:
        p.error("--mr-iid must be a positive number")
    if a.sha is not None and not re.fullmatch(r"[0-9a-f]{7,40}", a.sha):
        p.error("--sha must be a commit hash")
    return a


def main(argv: list[str] | None = None, runner: Runner = forge.default_runner) -> int:
    a = parse(argv)
    g = GitLab(scoped(runner, a.host, a.project_id))
    return 0 if run_checks(g, a.mr_iid, sha=a.sha) else 1


if __name__ == "__main__":
    sys.exit(main())
