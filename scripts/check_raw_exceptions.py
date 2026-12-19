#!/usr/bin/env python3
"""Fail when code in src/moshpit puts raw exception text where it can leave the machine.

A response or an event can carry the exception's own text, and that text can hold paths, tokens and other secrets.
Put a clean message in its place: the error's code or type, or a fixed sentence.

A hit is a line that uses the name bound by an `except ... as NAME` in the same file (or e/exc/err/error) as
str(NAME), repr(NAME), {NAME}, {NAME!r}, {NAME!s}, NAME.args, "%s" % NAME, .format(NAME), or calls
traceback.format_exc() / print_exc(). Also `detail=str(`. Skipped: comments, log/logger/logging .debug/info/warning/
warn/error/exception/critical calls and print(..., file=sys.stderr).

Allowlist scripts/raw-exceptions-allowlist.txt, one `path :: line :: reason` per line, `#` starts a comment.
The key is the path plus the line text with spaces collapsed (never a line number). N listed copies allow N hits.
An entry with fewer hits than copies is stale and fails too.

Usage: check_raw_exceptions.py [root]   exit 0 clean, 1 hits or stale entries, 2 cannot run
"""
import os
import re
import sys
from collections import Counter

LIST = "scripts/raw-exceptions-allowlist.txt"
DEFAULT_NAMES = {"e", "exc", "err", "error"}
EXCEPT_AS = re.compile(r"\bexcept\b[^:\n]*\bas\s+(\w+)\s*:")
NAME_FREE = re.compile(r"detail=str\(|\btraceback\.format_exc\(|\bprint_exc\(")
SKIP = re.compile(r"^\s*(#|(self\.)?(log|logger|logging)\.(debug|info|warning|warn|error|exception|critical)\("
                  r"|print\(.*file\s*=\s*sys\.stderr)")


def norm(text: str) -> str:
    return " ".join(text.split())


def shapes(names: set[str]) -> re.Pattern:
    n = "|".join(re.escape(x) for x in sorted(names))
    return re.compile(
        rf"\b(str|repr)\(\s*({n})\s*\)"
        rf"|\{{\s*({n})\s*(![rs])?\s*\}}"
        rf"|\b({n})\.args\b"
        rf"|%\s*\(?\s*({n})\b"
        rf"|\.format\([^)]*\b({n})\b"
    )


def hits_in(path: str) -> list[tuple[int, str]]:
    with open(path, encoding="utf-8", errors="replace") as fh:
        lines = fh.read().splitlines()
    names = set(DEFAULT_NAMES)
    for ln in lines:
        names.update(EXCEPT_AS.findall(ln))
    pat = shapes(names)
    return [(i, ln) for i, ln in enumerate(lines, 1)
            if not SKIP.match(ln) and (NAME_FREE.search(ln) or pat.search(ln))]


def load_allowlist() -> Counter:
    allowed: Counter = Counter()
    if not os.path.isfile(LIST):
        return allowed
    with open(LIST, encoding="utf-8") as fh:
        for raw in fh:
            raw = raw.rstrip("\n")
            if not raw.strip() or raw.startswith("#"):
                continue
            parts = raw.split(" :: ")
            if len(parts) < 3 or not parts[-1].strip() or not parts[0].strip() or not norm(" :: ".join(parts[1:-1])):
                print(f"{LIST}: '{raw}' needs 'path :: line :: reason'")
                sys.exit(2)
            allowed[(parts[0].strip(), norm(" :: ".join(parts[1:-1])))] += 1
    return allowed


def main() -> int:
    root = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    try:
        os.chdir(root)
        allowed = load_allowlist()
    except OSError as err:
        print(f"raw-exceptions check could not run: {type(err).__name__}")
        return 2
    seen: Counter = Counter()
    bad = []
    for d, dirs, files in os.walk("src/moshpit"):
        dirs[:] = sorted(x for x in dirs if x != "__pycache__")
        for f in sorted(files):
            if not f.endswith(".py"):
                continue
            path = os.path.join(d, f)
            for no, text in hits_in(path):
                key = (path, norm(text))
                seen[key] += 1
                if seen[key] > allowed[key]:
                    bad.append(f"{path}:{no}:{text}")
    stale = [f"stale allowlist entry ({allowed[k] - seen[k]} unused): {k[0]} :: {k[1]}"
             for k in sorted(allowed) if allowed[k] > seen[k]]
    for line in bad + stale:
        print(line)
    if bad:
        print("raw exception text in a response or event: put a clean message in its place (the error's code or "
              f"type, or a fixed sentence), or add the file and line to {LIST} with a reason")
    if stale:
        print(f"remove the stale entries from {LIST}")
    return 1 if bad or stale else 0


if __name__ == "__main__":
    sys.exit(main())
