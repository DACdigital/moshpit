"""A short map of a branch for prompts: tracked files, and the public classes and functions of Python files.
A reviewer sees a task branch alone; the map shows what main already has, so the review can flag duplicates."""

import ast
import subprocess

from moshpit.gitsafe import no_programs
from moshpit.privacy import git_env

MAX_CHARS = 6000
SKIP_PREFIXES = (".moshpit/", ".worktrees/", "docs/", ".github/")


def _git(repo: str, *args: str) -> str:
    r = subprocess.run(["git", "-C", repo, *no_programs(repo), *args], capture_output=True, text=True, env=git_env())
    return r.stdout if r.returncode == 0 else ""


def _names(source: str) -> list[str]:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []
    out = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
            methods = [n.name for n in node.body
                       if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and not n.name.startswith("_")]
            out.append(f"class {node.name}" + (f" ({', '.join(methods)})" if methods else ""))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_"):
            out.append(f"def {node.name}")
    return out


def code_map(repo: str, ref: str, max_chars: int = MAX_CHARS) -> str:
    """One line per file; Python files list their public names. Cut at max_chars."""
    files = [f for f in _git(repo, "ls-tree", "-r", "--name-only", ref).splitlines()
             if f and not f.startswith(SKIP_PREFIXES)]
    lines = []
    for f in files:
        if f.endswith(".py") and not f.startswith("tests/") and "/tests/" not in f:
            names = _names(_git(repo, "show", f"{ref}:{f}"))
            lines.append(f"{f}: {'; '.join(names)}" if names else f)
        else:
            lines.append(f)
    text: list[str] = []
    used = 0
    for line in lines:
        if used + len(line) + 1 > max_chars:
            text.append(f"... and {len(lines) - len(text)} more files")
            break
        text.append(line)
        used += len(line) + 1
    return "\n".join(text) or "(empty)"
