"""Module-level state a function of the same module changes, unless ALLOWED below says why it may.

Hidden process state: a module-level name — whatever its type: a set, dict, WeakSet, defaultdict, a
counter, a comprehension result, a plain bool — that a function in the same module mutates or rebinds.
Whether a call warns, caches or accumulates then depends on what ran before, and a test cannot start
fresh without clearing a private name. This check is a reminder for reviewers, not a security guard:
it walks src/ with ast and reports a module-level name when a function of the same module changes it —
a `global` statement, an augmented assignment, a subscript or attribute assignment, a `del`, or one of
the mutating method calls in _MUTATING_METHODS. A shadow is honoured only when the name is a parameter
of the function, or is bound by a plain assignment in it or in an enclosing function. What it does not
see: a shadow made by a rarer binding — an augmented assignment, a for or with target, except-as, a
comprehension or walrus target, a lambda parameter, *args or **kwargs (such a shadow then reports a
false alarm, loud by design, not a missed mutation); mutation through an alias (a local bound to the
object, a helper in another module, a chain below an attribute); a change made from another module;
names bound by an import (a listed method call on an imported module is that module's function —
`po.add` — and mutating an object that lives in another module is the cross-module case above); a
cache made by a decorator (`lru_cache`), and class attributes changed through `self` or `cls`; and
anything outside src/.
An ALLOWED entry is a decision a reviewer sees; the hygiene test keeps the list live, because a stale
entry hides a future regression.
"""

import ast
import itertools
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"

# (file relative to src, module-level name): the one-line reason this state is allowed to exist.
ALLOWED = {
    ("moshpit/worktree.py", "_review_locks"): "one lock per project and reviewer's folder, so two starts do not remake it at once",
    ("moshpit/db.py", "_live"): "connections of this process, so a write can find the one a thread owns",
    ("moshpit/db.py", "_stamp"): "counter stamped on each connection's last use, to order them by recency",
    ("moshpit/flow/checks.py", "_repo_locks"): "one lock per repo path, for the git commands that change its worktree list",
    ("moshpit/flow/earlier.py", "_on_main"): "passing runs of main, keyed by repo, main commit and command; at most MAX_KEPT",
    ("moshpit/flow/snapshot.py", "_held"): "the lock of each copy this process made, so no start of moshpit removes one in use; left at remove",
    ("moshpit/flow/plan_run.py", "_busy"): "the projects whose plan pull request step runs now, so a second caller sends nothing; left when the step ends",
    ("moshpit/flow/roadmap_view.py", "_locks"): "project -> [lock, users]; removed when the last user leaves",
    ("moshpit/gates/engine.py", "_SEGMENT_SEARCHES"): "cumulative str.find count; a test reads it to prove a bound and resets it first",
    ("moshpit/gitsafe.py", "_version_ok"): "the host git version is checked once per process",
    ("moshpit/mirror.py", "_open"): "the lock files this thread holds, so a second open in one thread is refused, not a hang",
    ("moshpit/neutral.py", "_data_dir"): "the data dir of this process, set where it is chosen; cleared between tests by conftest",
    ("moshpit/privacy.py", "_warned"): "log each problem once; cleared between tests by conftest",
    ("moshpit/runs/routes.py", "_load_warned"): "log each problem once; cleared between tests by conftest",
    ("moshpit/sandbox.py", "_protected"): "moshpit data dirs: appended once at start by protect(), read at each sandbox call; what a test adds is dropped by conftest",
    ("moshpit/sandbox.py", "_probe"): "the bwrap probe result per executable, cached for the process lifetime",
    ("moshpit/sandbox.py", "_seat_dbs"): "moshpit database paths: appended at start, read at each call for the seats' config dirs; what a test adds is dropped by conftest",
    ("moshpit/workers/claude.py", "_cli_path"): "the found claude CLI path, cached once per process",
    ("moshpit/workers/claude.py", "_staged"): '{"path", "sha256"} of the staged CLI copy, set by stage_wrapper',
    ("moshpit/workers/readonly.py", "WORK"): "the read-only guard's work counter; tests read it to prove a bound, nothing else does",
}

_MUTATING_METHODS = frozenset({"add", "append", "appendleft", "clear", "difference_update", "discard",
                               "extend", "insert", "intersection_update", "move_to_end", "pop", "popleft",
                               "popitem", "remove", "reverse", "setdefault", "sort",
                               "symmetric_difference_update", "update"})

_FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)


def _root_name(node: ast.expr) -> str | None:
    """The name an expression is rooted at: subscript and attribute chains (x[a][b], x.a.b) lead back to x."""
    while isinstance(node, (ast.Subscript, ast.Attribute)):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def _bound_names(target: ast.expr) -> list[str]:
    """Names a binding target binds: `x`, or every name inside `a, b`, `[a, b]` or `*rest`."""
    names: list[str] = []
    if isinstance(target, ast.Name):
        names.append(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for element in target.elts:
            names.extend(_bound_names(element))
    elif isinstance(target, ast.Starred):
        names.extend(_bound_names(target.value))
    return names


def _targets(node: ast.stmt) -> list[ast.expr]:
    """The assignment targets of an Assign or AnnAssign node."""
    return node.targets if isinstance(node, ast.Assign) else [node.target]


def _module_candidates(tree: ast.Module) -> dict[str, int]:
    """name -> line for every name bound at module level: assignments, annotations, loop and with targets,
    and function and class names. Names bound by an import are not candidates (the module docstring).
    Descends into a module-level if/try/while/with/for body (those bindings are module level too); never
    into a function or class body."""
    found: dict[str, int] = {}

    def bind(target: ast.expr, lineno: int) -> None:
        for name in _bound_names(target):
            found.setdefault(name, lineno)

    def visit(stmt: ast.stmt) -> None:
        if isinstance(stmt, (*_FUNCTION_NODES, ast.ClassDef)):
            found.setdefault(stmt.name, stmt.lineno)
            return  # the body is another scope
        if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            for target in _targets(stmt):
                bind(target, stmt.lineno)
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            bind(stmt.target, stmt.lineno)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                if item.optional_vars is not None:
                    bind(item.optional_vars, stmt.lineno)
        elif isinstance(stmt, (ast.If, ast.While)):
            for child in itertools.chain(stmt.body, stmt.orelse):
                visit(child)
        elif isinstance(stmt, (ast.Try, ast.TryStar)):
            bodies = [stmt.body, stmt.orelse, stmt.finalbody]
            bodies += [handler.body for handler in stmt.handlers]
            for child in itertools.chain.from_iterable(bodies):
                visit(child)

    for stmt in tree.body:
        visit(stmt)
    return found


def _scope_of(func: ast.FunctionDef, cache: dict) -> tuple[set[str], set[str]]:
    """(locally bound names, `global`-declared names) of one function's own body: parameters and plain
    assignment targets — not the rarer bindings the module docstring names, and not a nested function's
    body. Each nested function is another scope, scanned with these names as its enclosing locals."""
    if func in cache:
        return cache[func]
    local: set[str] = set()
    declared: set[str] = set()
    args = func.args
    for group in (args.posonlyargs, args.args, args.kwonlyargs):
        local.update(argument.arg for argument in group)

    def walk(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, _FUNCTION_NODES):
                continue  # its own scope, scanned from the module below
            elif isinstance(child, ast.Global):
                declared.update(child.names)
            elif isinstance(child, (ast.Assign, ast.AnnAssign)):
                for target in _targets(child):
                    local.update(_bound_names(target))
            walk(child)

    walk(func)
    cache[func] = (local, declared)
    return local, declared


def _evidence(func: ast.FunctionDef, candidates: dict[str, int], effective: set[str]) -> set[str]:
    """Candidate names this function's own body changes: a `global` declaration, an augmented assignment,
    a subscript or attribute assignment, a `del`, or a mutating method call rooted at the name. A name the
    function takes as a parameter or binds by a plain assignment (or an enclosing function does) shadows
    it and is not evidence."""
    changed: set[str] = set()

    def flag(name: str | None) -> None:
        if name is not None and name in candidates and name not in effective:
            changed.add(name)

    def walk(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, _FUNCTION_NODES):
                continue
            elif isinstance(child, ast.Global):
                for name in child.names:
                    flag(name)
            elif isinstance(child, (ast.Assign, ast.AnnAssign)):
                for target in _targets(child):
                    if isinstance(target, (ast.Subscript, ast.Attribute)):
                        flag(_root_name(target))
            elif isinstance(child, ast.AugAssign):
                if not isinstance(child.target, ast.Name):  # a bare `x += 1` binds locally; `global x` covers it
                    flag(_root_name(child.target))
            elif isinstance(child, ast.Delete):
                for target in child.targets:
                    flag(_root_name(target))
            elif isinstance(child, ast.Call):
                call = child.func
                if isinstance(call, ast.Attribute) and call.attr in _MUTATING_METHODS:
                    flag(_root_name(call.value))
            walk(child)

    walk(func)
    return changed


def mutable_module_state(source: str) -> list[tuple[str, int]]:
    """(name, line) of every module-level name a function of this module mutates or rebinds."""
    tree = ast.parse(source)
    candidates = _module_candidates(tree)
    if not candidates:
        return []
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    scopes: dict[ast.AST, tuple[set[str], set[str]]] = {}
    changed: set[str] = set()
    for func in [node for node in ast.walk(tree) if isinstance(node, _FUNCTION_NODES)]:
        local, declared = _scope_of(func, scopes)
        effective = set(local)
        node = func
        while (parent := parents.get(node)) is not None:
            if isinstance(parent, _FUNCTION_NODES):
                effective |= _scope_of(parent, scopes)[0]
            node = parent
        effective -= declared
        changed |= _evidence(func, candidates, effective)
    return sorted((name, candidates[name]) for name in changed)


# One row per mutation form: the source the scan is fed and the names it must report. The last rows are
# the shadows and reads it must stay quiet about.
_FORMS = [
    ("global statement rebinds", "flag = False\n\n\ndef f():\n    global flag\n    flag = True\n", ("flag",)),
    ("global augmented assignment", "stamp = 0\n\n\ndef f():\n    global stamp\n    stamp += 1\n", ("stamp",)),
    ("augmented subscript assignment", "counts = {}\n\n\ndef f(key):\n    counts[key] += 1\n", ("counts",)),
    ("augmented attribute assignment", "state = make()\n\n\ndef f():\n    state.count += 1\n", ("state",)),
    ("subscript assignment", "table = [0]\n\n\ndef f():\n    table[0] = 1\n", ("table",)),
    ("nested subscript assignment", "grid = {}\n\n\ndef f(row, col):\n    grid[row][col] = 1\n", ("grid",)),
    ("attribute assignment", "state = make()\n\n\ndef f():\n    state.ready = True\n", ("state",)),
    ("del subscript", "cache = {}\n\n\ndef f(key):\n    del cache[key]\n", ("cache",)),
    ("del attribute", "pool = make()\n\n\ndef f():\n    del pool.idle\n", ("pool",)),
    ("WeakSet add", "live = weakref.WeakSet()\n\n\ndef f(conn):\n    live.add(conn)\n", ("live",)),
    ("list sort", "items = []\n\n\ndef f():\n    items.sort()\n", ("items",)),
    ("list reverse", "items = []\n\n\ndef f():\n    items.reverse()\n", ("items",)),
    ("set difference_update", "seen = set()\n\n\ndef f(more):\n    seen.difference_update(more)\n", ("seen",)),
    ("set intersection_update", "seen = set()\n\n\ndef f(more):\n    seen.intersection_update(more)\n", ("seen",)),
    ("set symmetric_difference_update",
     "seen = set()\n\n\ndef f(more):\n    seen.symmetric_difference_update(more)\n", ("seen",)),
    ("defaultdict append through a subscript", "buckets = defaultdict(list)\n\n\n"
     "def f(key, value):\n    buckets[key].append(value)\n", ("buckets",)),
    ("bound inside a module-level if block", "if DEBUG:\n    trace = []\nelse:\n    trace = None\n\n\n"
     "def f(x):\n    trace.append(x)\n", ("trace",)),
    ("bound inside a module-level try", "try:\n    trace = []\nexcept OSError:\n    trace = None\n\n\n"
     "def f(x):\n    trace.append(x)\n", ("trace",)),
    ("bound by a module-level for", "for cache in [{}, {}]:\n    pass\n\n\ndef f(key):\n    cache[key] = 1\n",
     ("cache",)),
    ("bound by a module-level with", "with ctx() as guard:\n    pass\n\n\ndef f():\n    guard.add(1)\n",
     ("guard",)),
    ("bound by a tuple unpack", "a, b = [], []\n\n\ndef f(x):\n    a.append(x)\n    b.append(x)\n", ("a", "b")),
    ("bound by a starred target", "first, *rest = [], []\n\n\ndef f(x):\n    rest.append(x)\n", ("rest",)),
    ("bound by a def statement", "def handler():\n    pass\n\n\ndef f():\n    global handler\n    handler = None\n",
     ("handler",)),
    ("comprehension value", "seen = {x for x in range(3)}\n\n\ndef f(x):\n    seen.add(x)\n", ("seen",)),
    ("mutation in a nested function", "items = []\n\n\ndef outer():\n    def inner():\n        items.append(1)\n"
     "    return inner\n", ("items",)),
    ("a local shadow is not reported", "items = []\n\n\ndef f():\n    items = []\n    items.append(1)\n"
     "    return items\n", ()),
    ("an enclosing function's local shadows it", "items = []\n\n\ndef outer():\n    items = []\n\n"
     "    def inner():\n        items.append(1)\n    return inner\n", ()),
    ("a parameter shadow is not reported", "items = []\n\n\ndef f(items):\n    items.append(1)\n", ()),
    ("a read is not reported", 'SEEDS = {"a"}\n\n\ndef f(x):\n    return x in SEEDS\n', ()),
    ("a call on an imported module is not reported", "from moshpit.flow import po\n\n\ndef f(conn):\n    po.add(conn)\n", ()),
]


@pytest.mark.parametrize("label,source,expected", _FORMS, ids=[label for label, _, _ in _FORMS])
def test_the_scan_reports_every_mutation_form(label, source, expected):
    """One row per form: whatever the type of the name, the scan reports what a function of the module
    changes, and stays quiet about locals and parameters that shadow it."""
    found = sorted(name for name, _ in mutable_module_state(source))
    assert found == sorted(expected)


@pytest.mark.parametrize("method", sorted(_MUTATING_METHODS))
def test_every_listed_mutating_method_is_a_form(method):
    """Each method of the list is fed its own row: the row reddens when the scan stops matching method calls
    (its Call branch). The rows are generated from the list, so dropping a method drops its row; the table
    rows and allow-list entries that use it redden instead."""
    source = f"items = []\n\n\ndef f(value):\n    items.{method}(value)\n"
    assert {name for name, _ in mutable_module_state(source)} == {"items"}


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