#!/usr/bin/env python3
"""Read the review verdict from the first line of a PR comment or review body.

Used by .github/workflows/agent-review.yml. The body is untrusted text: it is read from the BODY environment
variable, never from the command line, and only the first line is looked at.

The first line must be exactly `Round N (model): approve` or `Round N (model): changes requested`.
N is 1 to 6 ASCII digits, the model is one word of at most 32 characters (letters, digits, dot, dash, underscore).
Anything else (extra text, other case, leading space, verdict on a later line) is no verdict.

Prints `state<TAB>description` and exits 0 for a verdict. Prints nothing and exits 1 when there is none.
The description is at most 56 characters (round number up to 6 digits, model up to 32), far under the 140 GitHub allows.
Exit 1 is reserved for "no verdict"; the workflow treats any other non-zero exit as a failure.

Two more modes pick the newest verdict among the reviews of a pull request (all input from files, never the command line):
  candidates REVIEWS_FILE SHA              print the logins whose review on SHA has a verdict, one per line
  winner REVIEWS_FILE SHA ALLOWED_FILE     print the id of the newest verdict review on SHA by an allowed login
  result REVIEWS_FILE SHA ALLOWED_FILE     print `state<TAB>description` of that review, from its body in the list
Dismissed reviews do not count.
With INHERIT=1 in the environment (the workflow sets it when SHA is the head of the pull request) and no such verdict
on SHA, `candidates` lists the authors on every commit, and `result` answers `success` if the newest allowed verdict of
the whole pull request is an approval.
REVIEWS_FILE is the JSON of `gh api --paginate --slurp .../reviews`. ALLOWED_FILE has one login per line.
Nothing is printed when there is no such review.
"""
import json
import os
import re
import sys

VERDICT = re.compile(r"Round ([0-9]{1,6}) \(([A-Za-z0-9._-]{1,32})\): (approve|changes requested)")


def parse(body: str) -> tuple[str, str] | None:
    """Return (state, description) for a body whose first line is a verdict, else None."""
    first = body.split("\n", 1)[0]
    if first.endswith("\r"):
        first = first[:-1]
    m = VERDICT.fullmatch(first)
    if m is None:
        return None
    number, model, verdict = m.groups()
    if verdict == "approve":
        return "success", f"approved round {number} ({model})"
    return "failure", f"round {number}: changes requested"


LOGIN = re.compile(r"[A-Za-z0-9-]+")


def _flatten(reviews: list) -> list[dict]:
    """Accept a list of reviews or a list of pages (what `gh api --paginate --slurp` gives)."""
    out: list[dict] = []
    for item in reviews:
        if isinstance(item, list):
            out += [r for r in item if isinstance(r, dict)]
        elif isinstance(item, dict):
            out.append(item)
    return out


def _verdict_reviews(reviews: list, sha: str | None) -> list[tuple[str, int, str, tuple[str, str]]]:
    """(submitted_at, id, lower-case login, verdict) of every live review on sha (None: on any commit) with a verdict
    and a usable login."""
    found = []
    for r in _flatten(reviews):
        user = r.get("user")
        login = user.get("login") if isinstance(user, dict) else None
        rid, when = r.get("id"), r.get("submitted_at")
        verdict = parse(r.get("body") or "") if isinstance(r.get("body") or "", str) else None
        if ((sha is not None and r.get("commit_id") != sha) or r.get("state") == "DISMISSED" or not isinstance(login, str) or LOGIN.fullmatch(login) is None
                or not isinstance(rid, int) or isinstance(rid, bool) or not isinstance(when, str) or not when
                or verdict is None):
            continue
        found.append((when, rid, login.lower(), verdict))
    return found


def candidate_authors(reviews: list, sha: str | None) -> list[str]:
    """The distinct logins that have a verdict review on sha: the ones whose permission must be looked up."""
    return sorted({login for _, _, login, _ in _verdict_reviews(reviews, sha)})


def _winner(reviews: list, allowed: set[str], sha: str | None) -> tuple[str, int, str, tuple[str, str]] | None:
    allowed = {a.lower() for a in allowed}
    ranked = [r for r in _verdict_reviews(reviews, sha) if r[2] in allowed]
    return max(ranked, key=lambda r: (r[0], r[1])) if ranked else None


def winning_review(reviews: list, allowed: set[str], sha: str) -> int | None:
    """Id of the newest verdict review on sha by an allowed author (submitted_at, then the higher id), else None."""
    w = _winner(reviews, allowed, sha)
    return w[1] if w else None


def winning_verdict(reviews: list, allowed: set[str], sha: str, inherit: bool = False) -> tuple[str, str] | None:
    """(state, description) of the newest verdict review on sha by an allowed author, else None.

    With inherit, a sha without such a review takes an approval over from the newest verdict on any commit."""
    w = _winner(reviews, allowed, sha)
    if w:
        return w[3]
    last = _winner(reviews, allowed, None) if inherit else None
    if last and last[3][0] == "success":
        return "success", "approved on an earlier commit"
    return None


def _read_json(path: str) -> list:
    data = json.loads(open(path, encoding="utf-8").read())
    return data if isinstance(data, list) else []


def selection(argv: list[str]) -> int:
    mode = argv[0]
    # From the environment, not an argument: an older copy of this script ignores it instead of failing.
    inherit = os.environ.get("INHERIT") == "1"
    if mode == "candidates" and len(argv) == 3:
        print("\n".join(candidate_authors(_read_json(argv[1]), None if inherit else argv[2])))
        return 0
    if mode == "winner" and len(argv) == 4:
        allowed = set(open(argv[3], encoding="utf-8").read().split())
        winner = winning_review(_read_json(argv[1]), allowed, argv[2])
        if winner is not None:
            print(winner)
        return 0
    if mode == "result" and len(argv) == 4:
        allowed = set(open(argv[3], encoding="utf-8").read().split())
        found = winning_verdict(_read_json(argv[1]), allowed, argv[2], inherit)
        if found is not None:
            print(f"{found[0]}\t{found[1]}")
        return 0
    print("usage: candidates REVIEWS SHA | winner|result REVIEWS SHA ALLOWED", file=sys.stderr)
    return 2


def main() -> int:
    if len(sys.argv) > 1:
        return selection(sys.argv[1:])
    result = parse(os.environ.get("BODY", ""))
    if result is None:
        return 1
    print(f"{result[0]}\t{result[1]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
