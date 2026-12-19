"""Project code starts in one place only: moshpit.sandbox.run_project_command. This guard reads every src file."""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "moshpit"
RUNNER = SRC / "sandbox.py"
SUBPROCESS_CALLS = {"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput"}
ASYNC_CALLS = {"create_subprocess_exec", "create_subprocess_shell"}
# Files whose subprocess calls start only a fixed tool of moshpit's own (git, a forge CLI, the agent CLI), never a
# project command. A call in them must name its program as a string literal, or be listed in FIXED_TOOL_CALLS.
FIXED_TOOL_FILES = {
    "flow/hygiene.py", "flow/codemap.py", "template.py", "flow/acceptance.py", "flow/gitio.py", "flow/checks.py",
    "worktree.py", "integrations/push.py", "integrations/review_post.py", "gates/autonomy.py",
    "gates/approvals.py", "api.py",
}
FIXED_TOOL_CALLS = {  # (file, enclosing function): why it is not a project command
    ("integrations/forge.py", "default_runner"): "argv built by forge.py for gh or glab",
    ("workers/claude.py", "<async>"): "the agent CLI's own `auth status`",
}
FIXED_PROGRAMS = {"git"}


def _files():
    return sorted(p for p in SRC.rglob("*.py") if p != RUNNER)


def _calls(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
            owner = ast.unparse(f.value) if isinstance(f, ast.Attribute) else ""
            yield node, name, owner


def test_the_runner_module_exists():
    assert RUNNER.is_file(), "src/moshpit/sandbox.py holds run_project_command"


def test_no_shell_true_outside_the_runner():
    bad = []
    for p in _files():
        for node, _, _ in _calls(ast.parse(p.read_text())):
            for kw in node.keywords:
                if kw.arg == "shell" and not (isinstance(kw.value, ast.Constant) and kw.value.value is False):
                    bad.append(f"{p.relative_to(SRC)}:{node.lineno}")
    assert not bad, f"shell=True outside sandbox.py: {bad}"


def test_no_os_system_or_popen_outside_the_runner():
    bad = []
    for p in _files():
        for node, name, owner in _calls(ast.parse(p.read_text())):
            if owner == "os" and name in {"system", "popen", "execv", "execvp", "execl", "execlp", "spawnv", "spawnl"}:
                bad.append(f"{p.relative_to(SRC)}:{node.lineno}")
    assert not bad, f"os-level process start outside sandbox.py: {bad}"


def test_only_fixed_tools_start_outside_the_runner():
    """A subprocess call outside sandbox.py names its program as the literal "git" (or is a listed fixed tool)."""
    bad = []
    for p in _files():
        rel = str(p.relative_to(SRC))
        tree = ast.parse(p.read_text())
        for node, name, owner in _calls(tree):
            is_sub = (owner == "subprocess" and name in SUBPROCESS_CALLS) or \
                     (owner.endswith("asyncio") and name in ASYNC_CALLS)
            if not is_sub:
                continue
            first = node.args[0] if node.args else None
            literal = isinstance(first, ast.List) and first.elts and isinstance(first.elts[0], ast.Constant) \
                and first.elts[0].value in FIXED_PROGRAMS
            starred_git = isinstance(first, ast.List) and first.elts and isinstance(first.elts[0], ast.Starred) \
                and ast.unparse(first.elts[0].value) == "git"
            listed = any(rel == f and fn in ("<async>", _enclosing(tree, node)) for f, fn in FIXED_TOOL_CALLS)
            if not (literal or starred_git or listed):
                bad.append(f"{rel}:{node.lineno} {ast.unparse(first) if first else ''}")
            if rel not in FIXED_TOOL_FILES and not listed:
                bad.append(f"{rel}:{node.lineno} is not in the fixed-tool files")
    assert not bad, f"a project command may start only through run_project_command: {bad}"


def _enclosing(tree, target):
    best = ""
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if any(n is target for n in ast.walk(fn)):
                best = fn.name
    return best
