"""Does a recorded PO decision already cover this gate?

A decision can carry `- Covers: risky Bash(npm install*); spec T-35`. A gate it covers is approved at once, citing
the D-number, instead of going to the PO again. Pure functions, no database, so other callers can reuse them.

Covers must be narrow (PO, 2026-12-13): one command or one spec, never a wildcard over many.
"""

import re

from moshpit.gates.engine import match_every_command
from moshpit.netguard import NETWORK_TOOL
from moshpit.shellwords import INTERPRETERS

# Gates a decision may cover, and what selects the gate. Human-only gates (proposal, dependency, blocking
# question, merge with new dependencies) are never covered: the caller checks approvals.human_only first.
BY_ACTION = ("risky",)
BY_ID = ("spec", "merge")  # never budget: a cover must not skip the budget cap
COVERABLE = BY_ACTION + BY_ID
_ID = re.compile(r"^[A-Za-z][A-Za-z0-9]*-\d+$|^[A-Za-z][A-Za-z0-9._-]*$")
_SEPS = ("&&", "||", ";", "|", "\n", "`", "$(")


class CoverError(ValueError):
    pass


def check_pattern(pattern: str) -> str:
    """A risky pattern names one tool and, for Bash, one literal command; a single trailing * is the only wildcard."""
    p = pattern.strip()
    m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\((.+)\)", p)
    if not m:
        raise CoverError(f"'{p}' must look like Tool(command ...), e.g. Bash(npm install*)")
    if m.group(1) == NETWORK_TOOL:
        raise CoverError(f"'{p}': a yes for a network host is for one run; it cannot be covered")
    inner = m.group(2)
    if "*" in inner.rstrip("*") or inner.count("*") > 1:
        raise CoverError(f"'{p}': only one * at the end is allowed")
    if any(s in inner for s in _SEPS):
        raise CoverError(f"'{p}': one command only, no chains")
    words = inner.rstrip("*").split()
    if not words:
        raise CoverError(f"'{p}' is too wide: name the command")
    if m.group(1) != "Bash":
        if "*" in inner:
            raise CoverError(f"'{p}': a {m.group(1)} cover names one exact target, no *")
        return p
    if words[0].rsplit("/", 1)[-1] in INTERPRETERS or words[0].rsplit("/", 1)[-1] in ("curl", "wget"):
        raise CoverError(f"'{p}': {words[0]} runs or fetches anything; it cannot be covered")
    if inner.endswith("*") and (len(words) < 2 or words[1].startswith("-")):
        # `Bash(git*)` or `Bash(git -C*)` would also cover git push and every other git command
        raise CoverError(f"'{p}' is too wide: name the command and its subcommand, e.g. Bash(git status*)")
    return p


def parse(text: str | None) -> list[tuple[str, str]]:
    """`risky Bash(x*); spec T-3` -> [("risky", "Bash(x*)"), ("spec", "T-3")]. Raises CoverError on a bad entry."""
    out = []
    for part in _split(text or ""):
        part = part.strip()
        if not part:
            continue
        gate, _, sel = part.partition(" ")
        gate, sel = gate.strip(), sel.strip()
        if gate not in COVERABLE:
            raise CoverError(f"a decision cannot cover '{gate}' gates (only {', '.join(COVERABLE)})")
        if not sel:
            raise CoverError(f"'{part}': say which {'command' if gate in BY_ACTION else 'task or spec'}")
        if gate in BY_ACTION:
            sel = check_pattern(sel)
        elif not _ID.match(sel) or "*" in sel:
            raise CoverError(f"'{part}': name one task or spec id, no wildcards")
        out.append((gate, sel))
    return out


def _split(text: str) -> list[str]:
    """Split on ; outside parentheses, so a pattern may contain ; only inside (where check_pattern rejects it)."""
    parts, depth, cur = [], 0, ""
    for ch in text:
        depth += ch == "("
        depth -= ch == ")"
        if ch == ";" and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    parts.append(cur)
    return parts


def covering_decision(decisions: list[dict], gate: str, *, action: str | None = None, task_id: str | None = None,
                      item_id: str | None = None) -> tuple[dict, str] | None:
    """The newest live decision (not replaced, not made by the lead itself) that covers this gate, and the cover
    entry that matched. `decisions` is newest first, as po.list_decisions returns them."""
    if gate not in COVERABLE:
        return None
    for d in decisions:
        if d.get("replaced_by") or d.get("lead") or not d.get("covers"):
            continue
        try:
            entries = parse(d["covers"])
        except CoverError:
            continue  # a hand-edited bad line covers nothing
        for g, sel in entries:
            if g != gate:
                continue
            if g in BY_ACTION and action and match_every_command(sel, action):
                return d, f"{g} {sel}"
            if g in BY_ID and sel in {task_id, item_id} - {None}:
                return d, f"{g} {sel}"
    return None
