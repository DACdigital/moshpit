"""Merge hygiene (D-30): what a branch must not bring into main, whatever the reviewer saw.

Blockers: committed bytecode and absolute home paths in added lines. AI attribution in commit messages is a blocker
only when the user or the project switches it on; it is off by default.
Dependency files are not blockers; they make the merge a human-only decision (D-29).
"""

import json
import re
import subprocess
from pathlib import Path

import yaml

from moshpit import userconfig
from moshpit.flow.deps import is_dep_file
from moshpit.gitsafe import host_env, no_programs
from moshpit.privacy import PLAIN_DIFF
from moshpit.safe_read import read_text_safe

ATTRIBUTION = re.compile(
    r"^\s*(co-authored-by:.*(claude|anthropic|openai|chatgpt|gpt-|copilot|gemini|cursor|codeium|\bai\b)"
    r"|.*generated (with|by) .*(claude|ai\b|copilot|chatgpt)|.*claude\.ai/code)", re.I | re.M)
BYTECODE = re.compile(r"(^|/)__pycache__/|\.py[co]$|\.class$")
HOME = re.compile(r"(/home/[a-z_][a-z0-9_.-]*/|/Users/[A-Za-z][A-Za-z0-9_.-]*/|[A-Z]:\\Users\\[^\\]+\\)")
# Seat credentials belong to the build-time agents' owner, never to the product. Built from parts so this
# file does not trip its own check.
SEAT_TOKEN_ENV = re.compile("CLAUDE_CODE_" + "OAUTH_TOKEN")
SEAT_TOKEN_VALUE = re.compile("sk-ant-" + r"(oat|sid)\d*-")
SEAT_CRED_FILE = re.compile(r"(^|[/\\\s'\"=:~])\.credentials\.json\b")


def seat_credential_hits(text: str) -> list[str]:
    """Names of the seat credential patterns in text: the seat token env var, a seat token or session token
    value, a reference to a Claude credentials file. Never the matched text."""
    out = []
    if SEAT_TOKEN_ENV.search(text):
        out.append("seat token variable")
    if SEAT_TOKEN_VALUE.search(text):
        out.append("seat token value")
    if SEAT_CRED_FILE.search(text):
        out.append("credentials file reference")
    return out


def _git(repo: str, *args: str) -> str:
    """Git output as text. `core.quotepath=off` keeps non-ASCII file names unquoted in diff headers; bytes that are
    not UTF-8 are replaced, not an error."""
    out = subprocess.run(["git", "-C", repo, *no_programs(repo), "-c", "core.quotepath=off", *args], capture_output=True, check=True,
                         env=host_env(repo)).stdout
    return out.decode("utf-8", errors="replace")


def _changed_files(repo: str, base: str, branch: str, *options: str) -> list[str]:
    """The files the branch changes, by their real names: without -z git puts quotes around an odd name, and no rule
    for names matches it. --no-renames lists both names of a move."""
    out = _git(repo, "diff", "--name-only", "--no-renames", "-z", *options, f"{base}...{branch}")
    return [f for f in out.split("\0") if f]


def changed_files(repo: str, base: str, branch: str) -> list[str]:
    """The files the branch changes against base."""
    return _changed_files(repo, base, branch)


def shown(text: str) -> str:
    """Text an agent wrote, for a message or a prompt: a character that does not print (a line break, a terminal code,
    a change of writing direction) becomes its escape."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in text)


def _project_yaml(project: dict, *keys: str, missing: object = None) -> object:
    """A value of the project's .moshpit/project.yaml, `missing` when the file does not name it, None when the file
    cannot be read."""
    try:
        data = yaml.safe_load(read_text_safe(Path(project["repo_path"]) / ".moshpit" / "project.yaml")) or {}
        for key in keys[:-1]:
            data = data.get(key) or {}
        return data.get(keys[-1], missing)
    except (OSError, ValueError, yaml.YAMLError, RecursionError, AttributeError, KeyError, TypeError):
        # ValueError: not UTF-8. RecursionError: nested too deep
        return None


def task_evidence_on(project: dict) -> bool:
    """Must a builder report what it ran on moshpit_done? Yes, unless .moshpit/project.yaml has `task_evidence: false`."""
    return _project_yaml(project, "task_evidence") is not False


def agent_browser_on(project: dict) -> bool:
    """May the builders of UI tasks use a browser (`agent_browser` in .moshpit/project.yaml)? On unless it says
    otherwise: any other value than true, and a file that cannot be read, leave it off."""
    return _project_yaml(project, "agent_browser", missing=True) is True


def ai_attribution_on(project: dict) -> bool:
    """May the workers' commits carry AI attribution? Only when the project says so (`hygiene.ai_attribution`), and
    never while the rule that blocks it is on."""
    return _project_yaml(project, "hygiene", "ai_attribution") is True and not attribution_rule_on(project)


def attribution_rule_on(project: dict) -> bool:
    """The no-AI-attribution rule: the project's `hygiene.no_ai_attribution` in .moshpit/project.yaml wins, else the
    user config, else off."""
    value = _project_yaml(project, "hygiene", "no_ai_attribution")
    if isinstance(value, bool):
        return value
    return userconfig.no_ai_attribution()


def scan(repo: str, base: str, branch: str, attribution: bool = False, guard_acceptance: bool = False,
         own_tests: str | tuple[str, ...] | None = None, merged: tuple[str, ...] = ()) -> dict:
    """{blockers: [str], dependency_files: [str]} for the commits and files of branch that base lacks.
    attribution: also block AI attribution in commit messages (see attribution_rule_on).
    guard_acceptance: block a branch that touches .moshpit/scenarios/ or tests/acceptance/; only the
    po-agent and the test-agent may, so the caller sets it for every other role.
    own_tests: for a test-agent task, the one folder of those it may change ("" for none).
    merged: the paths the merge changes in main. Both rules read them too: with two merge bases, the branch's own diff
    compares with one of them and can leave out a file that the merge changes."""
    blockers: list[str] = []
    for block in _git(repo, "log", "--format=%h%x00%B%x01", f"{base}..{branch}").split("\x01"):
        if "\x00" not in block:
            continue
        sha, body = block.strip().split("\x00", 1)
        m = ATTRIBUTION.search(body) if attribution else None
        if m:
            blockers.append(f"commit {sha} has AI attribution: {m.group(0).strip()[:120]}")
    files = _changed_files(repo, base, branch, "--diff-filter=AM")
    blockers += [f"build output committed: {f}" for f in files if BYTECODE.search(f)]
    if guard_acceptance or own_tests is not None:
        from moshpit.flow.acceptance import PROTECTED, protected_files  # imported late: acceptance imports the flow
        seen = dict.fromkeys([*protected_files(repo, base, branch), *(f for f in merged if f.startswith(PROTECTED))])
        if guard_acceptance:
            blockers += [f"acceptance file changed by a builder: {f}" for f in seen]
        else:
            blockers += [f"acceptance file of another item changed: {f}" for f in seen
                         if not own_tests or not f.startswith(own_tests)]
    blockers += [f"seat credential file committed: {f}" for f in files if f.rsplit("/", 1)[-1] == ".credentials.json"]
    # git's own "binary" mark must not stop the credential check, so the diff is read as text; the home path check
    # stays with text files (a binary often carries the path of the tool that made it).
    binary = {f.removeprefix("-\t-\t") for f in _git(repo, "diff", "--numstat", *PLAIN_DIFF, "--no-renames", f"{base}...{branch}").split("\n")
              if f.startswith("-\t-\t")}
    path = None
    in_header = False  # between "diff --git" and the first "@@": only here do "---" and "+++" lines mean a file
    for line in _git(repo, "diff", *PLAIN_DIFF, "-U0", "--text", "--no-color", "--no-renames", f"{base}...{branch}").split("\n"):
        if line.startswith("diff --git "):
            path, in_header = None, True
        elif in_header and line.startswith("+++ "):
            # As --numstat writes it: an odd name stays in quotes, with its b/ inside them. git ends a name with a space
            # in a tab.
            path = re.sub(r'^("?)b/', r"\1", line[4:]).rstrip("\t")
        elif line.startswith("@@"):
            in_header = False
        elif line.startswith("+") and not in_header and path:
            if path not in binary and HOME.search(line):
                blockers.append(f"absolute home path in {path}: {line[1:].strip()[:120]}")
            blockers += [f"seat credential in {path}: {hit}" for hit in seat_credential_hits(line[1:])]
    return {"blockers": [shown(b) for b in blockers[:50]], "dependency_files": dependency_files(repo, base, branch)}


def dependency_files(repo: str, base: str, branch: str) -> list[str]:
    """Dependency files the branch adds, changes, deletes or moves; moving one away is not hidden."""
    return [f for f in _changed_files(repo, base, branch) if is_dep_file(f)]


def message(found: dict) -> str:
    return "; ".join(found["blockers"][:10]) + (f" (and {len(found['blockers']) - 10} more)"
                                                if len(found["blockers"]) > 10 else "")


__all__ = ["scan", "message", "Path"]


def task_owns(task: dict) -> list[str]:
    """The task's owns list, from a row (JSON text) or a task dict (a list)."""
    owns = task.get("owns")
    return (json.loads(owns) if isinstance(owns, str) else owns) or []


def outside_owns(repo: str, base: str, branch: str, owns: list[str]) -> list[str]:
    """Files the branch changes that the task does not own (a file, or a file inside an owned folder), as `shown`: the
    names go into a prompt and onto the gate card. Empty when the task has no owns list (older plans)."""
    owned = [o.strip().strip("/").removeprefix("./") for o in owns if o.strip()]
    if not owned:
        return []
    files = _changed_files(repo, base, branch)
    return [shown(f) for f in files if not any(f == o or f.startswith(o + "/") for o in owned)]


GATES_FILE = ".moshpit/gates.yaml"


def _gates_at(repo: str, ref: str):
    """The parsed gates.yaml at `ref`: {} if the file is not there, None if it cannot be parsed."""
    r = subprocess.run(["git", "-C", repo, *no_programs(repo), "show", f"{ref}:{GATES_FILE}"], capture_output=True,
                       env=host_env(repo))
    if r.returncode != 0:
        return {}
    try:
        data = yaml.safe_load(r.stdout.decode("utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError):
        return None
    return {} if data is None else data


def _key_diff(old, new, prefix: str = "") -> list[str]:
    """Dotted paths where two parsed mappings differ. A key present on one side only is one entry."""
    if isinstance(old, dict) and isinstance(new, dict):
        out: list[str] = []
        for k in {*old, *new}:
            path = f"{prefix}.{k}" if prefix else str(k)
            if k in old and k in new:
                out += _key_diff(old[k], new[k], path)
            else:
                out.append(path)
        return out
    return [] if old == new else [prefix]


def gates_changed(repo: str, base: str, branch: str) -> list[str]:
    """The keys of .moshpit/gates.yaml the branch changes against its merge-base with base, as dotted paths; [] when
    the branch does not touch the file. ["unparseable"] when either version cannot be read as a mapping. A change
    made on base after the branch started does not count."""
    if GATES_FILE not in _changed_files(repo, base, branch):
        return []
    old = _gates_at(repo, _git(repo, "merge-base", base, branch).strip())
    new = _gates_at(repo, branch)
    if not isinstance(old, dict) or not isinstance(new, dict):
        return ["unparseable"]
    return sorted(_key_diff(old, new)) or ["text only"]  # the file changed, no key did: still the human's call


KEYS_SHOWN = 20
KEY_LENGTH = 80
_KEY_UNSAFE = re.compile(r"[^\w .:/~@+-]")


def clean_key(key: str) -> str:
    """A key or file name from an agent, whole: without the home path, and in plain characters (no markup, no markdown,
    no line breaks)."""
    from moshpit.privacy import scrub_paths  # late: privacy is not needed to load this module
    return _KEY_UNSAFE.sub("?", scrub_paths(key))


def display_keys(keys: list[str]) -> list[str]:
    """The changed keys for a card or a note: each one through `clean_key` and cut to KEY_LENGTH; at most KEYS_SHOWN are
    listed, then "and N more"."""
    out = []
    for k in keys[:KEYS_SHOWN]:
        s = clean_key(str(k))
        out.append(s if len(s) <= KEY_LENGTH else s[:KEY_LENGTH - 3] + "...")
    if len(keys) > KEYS_SHOWN:
        out.append(f"and {len(keys) - KEYS_SHOWN} more")
    return out
