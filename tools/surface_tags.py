"""The surface tags a change touches: is a diff security-relevant, and which kinds of code does it reach.

Run: uv run python tools/surface_tags.py <base> <head> [--repo <path>]
`base` and `head` are git revisions in `--repo` (default: the current directory); the diff read is
`git diff base..head`. Prints one tag per line. Exit 0 when the diff was read, 2 when git or a revision failed.

The first tag, when present, is `security`. The default is security: the diff is tagged unless EVERY changed path is
on the allowlist below. A removed or renamed file is judged on its old and its new path; a mode change gets no
special pass. The allowlist is small on purpose, because a miss costs a skipped security review:
  - docs/** and any *.md, but nothing under a .claude directory (skills and settings steer agents);
  - style files under ui/ (.css, .scss, .sass, .less), not ui code;
  - tests/**/test_*.py that are NEW files. Changing, deleting or renaming an existing test is security, because
    that is how a guard is weakened.
Never allowlisted, whatever the extension: a path inside .claude, .github, scripts, .githooks or a hooks directory,
AGENTS.md, CLAUDE.md and GEMINI.md at any depth (they steer agents), and a symlink or submodule.

After `security` come the keyword tags (SURFACES, in table order). They are hints only: a tag fires when a changed
path (old or new) matches a path pattern or an added line (never a removed line) matches a line pattern. They
never decide `security`. Every pattern is a case-insensitive regex.
"""

import argparse
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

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
    "git": ([], [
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

SECURITY = "security"
_NEVER_DIRS = {".claude", ".github", "scripts", ".githooks", "hooks", ".husky"}  # any path component
_AGENT_FILES = {"AGENTS.MD", "CLAUDE.MD", "GEMINI.MD"}  # steer agents, at any depth (compared in upper case)
_STYLE_SUFFIXES = (".css", ".scss", ".sass", ".less")
_SYMLINK, _SUBMODULE = "120000", "160000"
_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


class Change(NamedTuple):
    status: str  # git's status letter: A, M, D, R, T, ...
    paths: list[str]  # one path, or the old and the new path of a rename or copy
    modes: tuple[str, str]  # old and new file mode


def _path_ok(path: str, status: str) -> bool:
    """Is this one path, changed with this status, on the allowlist?"""
    parts = path.split("/")
    if _NEVER_DIRS & set(parts) or parts[-1].upper() in _AGENT_FILES:
        return False
    low = path.lower()
    if (parts[0] == "docs" and len(parts) > 1) or low.endswith(".md"):
        return True
    if parts[0] == "ui" and low.endswith(_STYLE_SUFFIXES):
        return True
    return parts[0] == "tests" and status == "A" and parts[-1].startswith("test_") and parts[-1].endswith(".py")


def _change_ok(c: Change) -> bool:
    if _SYMLINK in c.modes or _SUBMODULE in c.modes:
        return False
    return all(_path_ok(p, c.status) for p in c.paths)


def _changes(raw: bytes) -> list[Change]:
    """The `git diff -z --raw` records: `:oldmode newmode oldsha newsha STATUS NUL path NUL [newpath NUL]`."""
    tok = raw.decode("utf-8", "surrogateescape").split("\0")
    out: list[Change] = []
    i = 0
    while i < len(tok) and tok[i]:
        if not tok[i].startswith(":"):
            raise RuntimeError(f"unreadable git diff --raw record: {tok[i]!r}")
        meta = tok[i][1:].split(" ")
        status = meta[4][0]
        n = 2 if status in "RC" else 1
        out.append(Change(status, tok[i + 1:i + 1 + n], (meta[0], meta[1])))
        i += 1 + n
    return out


def _added_lines(patch: str) -> list[str]:
    """The added lines of a `-U0` patch. Each hunk header says how many lines the hunk holds, so a `++` or `+++`
    line inside a hunk is an added line, and a header-looking line is never read as a header. Lines split on `\\n`
    only: `splitlines` would cut at \\r, \\x0c and others that can appear inside a line."""
    lines = patch.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        m = _HUNK.match(lines[i])
        i += 1
        if not m:
            continue
        old = int(m[1]) if m[1] is not None else 1
        new = int(m[2]) if m[2] is not None else 1
        while (old > 0 or new > 0) and i < len(lines):
            ln = lines[i]
            i += 1
            if ln.startswith("+"):
                out.append(ln[1:])
                new -= 1
            elif ln.startswith("-"):
                old -= 1
            elif not ln.startswith("\\"):  # a context line; `\ No newline at end of file` counts for nothing
                old -= 1
                new -= 1
    return out


def tags_in(changes: list[Change], added: list[str]) -> list[str]:
    """`security` unless every change is allowlisted, then the keyword hints in table order."""
    paths = [p for c in changes for p in c.paths]
    tags = [] if all(_change_ok(c) for c in changes) else [SECURITY]
    return tags + [tag for tag, path_re, line_re in _TABLE
                   if any(path_re.search(p) for p in paths) or any(line_re.search(ln) for ln in added)]


def _git_diff(repo: Path | str, base: str, head: str, *flags: str) -> bytes:
    cmd = ["git", "-C", str(repo), "-c", "core.quotepath=false", "diff", "-M", "--no-ext-diff", "--no-textconv",
           "--no-color", *flags, f"{base}..{head}"]
    r = subprocess.run(cmd, capture_output=True)
    if r.returncode != 0:
        msg = (r.stderr or r.stdout).decode("utf-8", "replace").strip()
        raise RuntimeError(f"git diff {base}..{head} failed: {msg}")
    return r.stdout


def tags_of(base: str, head: str, repo: Path | str) -> list[str]:
    """The tags of `git diff base..head` in `repo`. Raises RuntimeError with git's message when git fails."""
    changes = _changes(_git_diff(repo, base, head, "-z", "--raw"))
    patch = _git_diff(repo, base, head, "-U0").decode("utf-8", "replace")
    return tags_in(changes, _added_lines(patch))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Print the surface tags a git diff touches, one per line.")
    ap.add_argument("base", help="the base revision")
    ap.add_argument("head", help="the head revision")
    ap.add_argument("--repo", default=".", help="the git repo (default: the current directory)")
    a = ap.parse_args(argv)
    try:
        tags = tags_of(a.base, a.head, Path(a.repo))
    except (RuntimeError, OSError) as e:
        print(f"surface_tags: {e}", file=sys.stderr)
        return 2
    for tag in tags:
        print(tag)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
