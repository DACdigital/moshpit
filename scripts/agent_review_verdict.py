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
"""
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


def main() -> int:
    result = parse(os.environ.get("BODY", ""))
    if result is None:
        return 1
    print(f"{result[0]}\t{result[1]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
