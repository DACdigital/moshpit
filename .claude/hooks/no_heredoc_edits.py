#!/usr/bin/env python3
"""PreToolUse hook: refuse Bash commands that write files through the shell.

The worker brief (docs/worker-brief-template.md, section 1) says to change files with the Edit and Write
tools; this hook is the enforcement, registered in .claude/settings.json for the Bash tool. It refuses:
heredocs into python/perl/node/ruby or -c/-e/--eval one-liners that carry file-writing code, sed -i and
perl -i (also --in-place), and redirects whose target is under src/, tests/ or docs/. A heredoc into cat —
`git commit -m "$(cat <<'EOF' ... EOF)"` — is not an interpreter, so it stays allowed. The rule is aimed at
build and fix workers, but no role signal reaches a settings hook and the product's own workers launch with
setting_sources=[], so this applies to every session that reads this repo's settings; a refusal blocks the
call and shows the model the reason below.
"""

import json
import re
import sys

_REASON = ("this command writes files through the shell; use the Edit tool for existing files and the "
           "Write tool for new files (a heredoc into cat, e.g. git commit -m, stays allowed)")

_INTERPRETER = re.compile(r"\b(?:python[\d.]*|perl|node|ruby)\b")
_EVAL = re.compile(r"\s-(?:c|e)\b|\s--eval\b")
# File-writing code, heuristically: open() with a write/append/exclusive/create/update mode, any *write*( call
# (write, write_text, writeFileSync, File.write, fs.write, ...), fopen, anything under shutil, os.remove/
# rename/unlink/replace. A bare `>` is not here — redirects are judged by _REDIRECT below, so `> /dev/null`
# is not a file write. Read-only forms (open(...).read(), print) do not match.
_WRITE = re.compile(r"""open\s*\([^)]*["'][wax+>]|\b[\w.]*[Ww]rite[\w]*\s*\(|\bfopen\s*\(|\bshutil\.
                       |\bos\.(?:remove|rename|unlink|replace)\b""", re.X)
_SED_I = re.compile(r"\bsed(?:\s+-\S+)*\s+(?:-[\w]*i\b|--in-place\b)")
_PERL_I = re.compile(r"\bperl(?:\s+-\S+)*\s+(?:-[\w]*i\b|--in-place\b)")
# `>`, `>>`, `&>`, `&>>`, `>|`, `2>`, `2>>` followed by the target; fd duplication (`2>&1`, `>&2`) has no
# target and does not match. The target may be quoted; ./ prefixes are stripped before the check.
_REDIRECT = re.compile(r"""(?:&>>?|>>?|>\||\d>>?)\s*("[^"]*"|'[^']*'|[^\s;&|<>]+)""", re.X)
_PROTECTED = ("src/", "tests/", "docs/")


def _target(raw: str) -> str:
    t = raw.strip().strip("\"'")
    while t.startswith("./"):
        t = t[2:]
    return t


def decide(command: str) -> str | None:
    """The refusal reason for a Bash command, or None when the command is allowed."""
    if _SED_I.search(command) or _PERL_I.search(command):
        return _REASON + " (in-place editing)"
    for m in _REDIRECT.finditer(command):
        t = _target(m.group(1))
        if t.startswith(_PROTECTED):
            return _REASON + f" (redirect into {t})"
    if _INTERPRETER.search(command) and ("<<" in command or _EVAL.search(command)) and _WRITE.search(command):
        return _REASON
    return None


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return 0  # a hook that cannot parse its input must not block the call
    if payload.get("hook_event_name") not in (None, "PreToolUse") or payload.get("tool_name") != "Bash":
        return 0
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    reason = decide(command) if isinstance(command, str) else None
    if reason:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                 "permissionDecision": "deny",
                                                 "permissionDecisionReason": reason}}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())