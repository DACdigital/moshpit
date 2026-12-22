"""No module-level mutable state in src/ unless this test allows it with a one-line reason.

A set, dict, list or deque assigned at module level and mutated by the module is hidden process state:
whether a call warns, caches or accumulates then depends on what ran before, and a test cannot start
fresh without clearing a private name. The once-only warning flag in privacy.py made a warning test
flaky that way; this check keeps that class of state from coming back. It walks src/ with ast, lists
every module-level set/dict/list/deque the module mutates, and fails for any entry not on ALLOWED below.
An allow-list entry is a decision a reviewer sees, not a default; the hygiene test keeps the list live,
because a stale entry hides a future regression. The check itself is proven on a small source string, so
it reports state it has never seen. Out of scope on purpose: rebinding via `global`, mutation through an
alias or a helper that receives the container, and anything not under src/.
"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"

# (file relative to src, module-level name): the one-line reason this state is allowed to exist.
ALLOWED = {
    ("moshpit/sandbox.py", "_protected"): "moshpit data dirs: appended once at start by protect(), read at each sandbox call",
    ("moshpit/sandbox.py", "_seat_dbs"): "moshpit database paths: appended at start, read at each call for the seats' config dirs",
    ("moshpit/sandbox.py", "_probe"): "the bwrap probe result per executable, cached for the process lifetime",
    ("moshpit/flow/roadmap_view.py", "_locks"): "project -> [lock, users]; removed when the last user leaves",
    ("moshpit/flow/checks.py", "_repo_locks"): "one lock per repo path, for the git commands that change its worktree list",
    ("moshpit/runs/routes.py", "_load_warned"): "logged (project, message) pairs so the Runs poll does not spam; conftest clears it per test",
    ("moshpit/workers/readonly.py", "WORK"): "the read-only guard's work counter; tests read it to prove a bound, nothing else does",
}

_CONTAINERS = frozenset({"set", "dict", "list", "deque"})
_MUTATING_METHODS = frozenset({"add", "append", "extend", "insert", "remove", "pop", "popitem", "clear",
                               "update", "setdefault", "discard", "sort", "reverse"})


def _is_mutable_container(node: ast.expr) -> bool:
    """True for a set/dict/list/deque literal or constructor: {}, [], set(), dict(), list(), deque(),
    collections.deque()."""
    if isinstance(node, (ast.Dict, ast.List, ast.Set)):
        return True
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name) and func.id in _CONTAINERS:
            return True
        if isinstance(func, ast.Attribute) and func.attr in _CONTAINERS:  # collections.deque(...)
            return True
    return False


def _assigned_names(stmt: ast.stmt) -> list[ast.Name]:
    if isinstance(stmt, ast.Assign):
        return [t for t in stmt.targets if isinstance(t, ast.Name)]
    if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
        return [stmt.target]
    return []


def _mutated_names(tree: ast.Module) -> set[str]:
    """Names the module mutates anywhere in it: a mutating method call, a subscript assignment, a delete or
    an augmented assignment on the name."""
    mutated: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in _MUTATING_METHODS and isinstance(func.value, ast.Name):
                mutated.add(func.value.id)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
                    mutated.add(target.value.id)
        elif isinstance(node, ast.AugAssign):
            target = node.target
            if isinstance(target, ast.Name):
                mutated.add(target.id)
            elif isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
                mutated.add(target.value.id)
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    mutated.add(target.id)
                elif isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
                    mutated.add(target.value.id)
    return mutated


def mutable_module_state(source: str) -> list[tuple[str, int]]:
    """(name, line) of every module-level set/dict/list/deque the module mutates."""
    tree = ast.parse(source)
    candidates: dict[str, int] = {}
    for stmt in tree.body:  # module level only
        value = getattr(stmt, "value", None)
        if value is None or not _is_mutable_container(value):
            continue
        for name in _assigned_names(stmt):
            candidates.setdefault(name.id, stmt.lineno)
    if not candidates:
        return []
    mutated = _mutated_names(tree)
    return [(name, line) for name, line in candidates.items() if name in mutated]


def test_src_has_no_unlisted_mutated_module_state():
    unlisted = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        for name, lineno in mutable_module_state(path.read_text()):
            if (rel, name) not in ALLOWED:
                unlisted.append(f"{rel}:{lineno}: {name}")
    assert not unlisted, (
        "module-level state the module mutates makes a test depend on what ran before it; remove the state "
        "or add it to ALLOWED with a one-line reason: " + "; ".join(unlisted))


def test_the_allow_list_holds_only_live_entries_with_a_reason():
    problems = []
    for (rel, name), reason in sorted(ALLOWED.items()):
        path = SRC / rel
        if not path.is_file():
            problems.append(f"{rel}: no such file")
            continue
        if name not in {n for n, _ in mutable_module_state(path.read_text())}:
            problems.append(f"{rel}: {name} allowed but no longer mutated module state")
        if not reason.strip() or len(reason.splitlines()) != 1:
            problems.append(f"{rel}: {name} needs a one-line reason")
    assert not problems, "; ".join(problems)


def test_the_check_reports_a_new_one():
    """The check reports state it has never seen: a small source string, fed here."""
    source = """
from collections import deque

seen: set[str] = set()
cache = {}
table: list = []
queue = deque()
SEEDS = {"a", "b"}


def remember(item):
    seen.add(item)
    cache[item] = True
    table.append(item)
    queue.append(item)


def read(value):
    return value in SEEDS
"""
    found = {name for name, _ in mutable_module_state(source)}
    assert found == {"seen", "cache", "table", "queue"}  # SEEDS: a set literal nobody mutates, not reported