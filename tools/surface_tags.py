"""The surface tags a change touches: which kinds of code a diff reaches, from its changed paths and its added lines.

Run: uv run python tools/surface_tags.py <base> <head> [--repo <path>]
`base` and `head` are git revisions in `--repo` (default: the current directory); the diff read is
`git diff base..head`. Prints one tag per line, in the order of the SURFACES table below, for every tag the diff
touches; a diff that touches none prints nothing. Exit 0 when the diff was read, 2 when git or a revision failed.

The table is simple on purpose: a tag fires when a changed path matches one of its path patterns or an added line
(a `+` line of the diff, never a `+++` header, and never a removed line) matches one of its line patterns. Every
pattern is a case-insensitive regex; a path with special characters is read as git prints it.
"""

import argparse
import re
import subprocess
import sys
from pathlib import Path

# tag -> (path patterns, line patterns), in the order the tags print. Empty lists mean the tag reads one side only.
SURFACES: dict[str, tuple[list[str], list[str]]] = {
    "subprocess": ([], [
        r"subprocess", r"os\.popen", r"os\.fork", r"os\.exec", r"os\.posix_spawn", r"os\.spawn",
        r"Popen", r"check_output", r"check_call",
    ]),
    "files": ([], [
        r"\bopen\(", r"write_text", r"read_text", r"write_bytes", r"read_bytes", r"pathlib", r"\bPath\(",
        r"shutil", r"os\.remove", r"os\.unlink", r"os\.rename", r"os\.replace", r"os\.makedirs",
        r"\bmkdir\(", r"chmod", r"chown", r"mkstemp", r"TemporaryFile", r"TemporaryDirectory",
        r"os\.listdir", r"os\.walk", r"iterdir", r"\bglob\(",
    ]),
    "git": ([r"(^|/)\.git(/|$)"], [
        r"""["']git["']""", r"pygit2", r"gitpython",
        r"\bgit (add|bisect|branch|checkout|clean|clone|commit|diff|fetch|init|log|merge|pull|push|rebase"
        r"|reset|rev-parse|show|status|switch|tag)\b",
    ]),
    "shell": ([], [
        r"shell\s*=\s*(True|1)", r"os\.system", r"/bin/(ba|z|da)?sh\b", r"\b(ba|z)?sh -c\b",
        r"powershell", r"cmd\.exe", r"cmd /c",
    ]),
    "HTTP": ([], [
        r"\brequests\b", r"httpx", r"aiohttp", r"urllib", r"urlopen", r"https?://", r"\bfetch\(",
        r"websocket", r"\bcurl\b", r"\bwget\b", r"graphql", r"http\.client",
    ]),
    "secrets": ([
        r"(^|/)\.env(\.|$)", r"(^|/)secrets?(/|$)", r"credentials?(\.|$)", r"(^|/)\.netrc$", r"id_rsa",
        r"id_ed25519", r"\.pem$", r"\.p12$", r"\.pfx$", r"(^|/)vault(/|$)",
    ], [
        r"token", r"password", r"passwd", r"secret", r"api[_-]?key", r"credential", r"authorization",
        r"bearer", r"private[_-]?key", r"BEGIN [A-Z ]*PRIVATE KEY",
    ]),
    "migrations": ([r"(^|/)migrations?(/|$)", r"alembic", r"\.sql$"], [
        r"ALTER TABLE", r"CREATE TABLE", r"DROP TABLE", r"RENAME TABLE", r"ADD COLUMN", r"DROP COLUMN",
        r"CREATE INDEX", r"DROP INDEX", r"schema[_ ]version", r"alembic",
    ]),
    "concurrency": ([], [
        r"threading", r"asyncio", r"concurrent\.futures", r"ThreadPool", r"ProcessPool", r"multiprocessing",
        r"\bLock\b", r"RLock", r"Semaphore", r"Condition\(", r"Barrier", r"async def", r"\bawait\b",
        r"create_task", r"to_thread", r"run_in_executor",
    ]),
    "UI": ([
        r"(^|/)(ui|frontend|web|client|components)/", r"\.(tsx|jsx|vue|svelte|css|scss|sass|less|html|htm)$",
    ], [
        r"className", r"useState", r"useEffect", r"React", r"innerHTML", r"outerHTML", r"document\.",
        r"window\.", r"querySelector", r"addEventListener", r"<template", r"\bv-if\b", r"\bv-bind\b", r"@click\b",
    ]),
}

_NEVER = re.compile(r"(?!)")  # a tag with no patterns on one side never fires from that side
_TABLE = [(tag, re.compile("|".join(paths) or _NEVER.pattern, re.IGNORECASE),
           re.compile("|".join(lines) or _NEVER.pattern, re.IGNORECASE))
          for tag, (paths, lines) in SURFACES.items()]

_HDR = re.compile(r"^diff --git a/.+ b/(.+)$", re.MULTILINE)
_NEW = re.compile(r"^\+\+\+ b/(.+)$", re.MULTILINE)


def _changed_paths(diff: str) -> list[str]:
    """The paths the diff touches: the b/ side of every `diff --git` header, and every `+++ b/` target
    (`/dev/null`, a deleted file, is not a path)."""
    paths = _HDR.findall(diff) + [p for p in _NEW.findall(diff) if p != "/dev/null"]
    return paths


def tags_in(diff: str) -> list[str]:
    """The tags the diff touches, in the order of SURFACES: changed paths against the path patterns, added lines
    against the line patterns."""
    paths = _changed_paths(diff)
    added = [ln[1:] for ln in diff.splitlines() if ln.startswith("+") and not ln.startswith("+++")]
    return [tag for tag, path_re, line_re in _TABLE
            if any(path_re.search(p) for p in paths) or any(line_re.search(ln) for ln in added)]


def diff_of(base: str, head: str, repo: Path | str) -> str:
    """`git diff base..head` in `repo`. Raises RuntimeError with git's message when git fails."""
    r = subprocess.run(["git", "-C", str(repo), "diff", f"{base}..{head}"], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"git diff {base}..{head} failed: {(r.stderr or r.stdout).strip()}")
    return r.stdout


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Print the surface tags a git diff touches, one per line.")
    ap.add_argument("base", help="the base revision")
    ap.add_argument("head", help="the head revision")
    ap.add_argument("--repo", default=".", help="the git repo (default: the current directory)")
    a = ap.parse_args(argv)
    try:
        diff = diff_of(a.base, a.head, Path(a.repo))
    except (RuntimeError, OSError) as e:
        print(f"surface_tags: {e}", file=sys.stderr)
        return 2
    for tag in tags_in(diff):
        print(tag)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())