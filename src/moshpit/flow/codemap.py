"""A short map of a branch for prompts: tracked files, and the public classes and functions of Python files.
A reviewer sees a task branch alone; the map shows what main already has, so the review can flag duplicates."""

import ast
import subprocess

from moshpit.gitsafe import host_env, no_programs

MAX_CHARS = 6000
SKIP_PREFIXES = (".moshpit/", ".worktrees/", "docs/", ".github/")


def _git(repo: str, *args: str) -> bytes:
    """Git's output as bytes: text mode would turn a `\\r` in a file name into a newline."""
    r = subprocess.run(["git", "-C", repo, *no_programs(repo), *args], capture_output=True, env=host_env(repo))
    return r.stdout if r.returncode == 0 else b""


def shown(name: str) -> str:
    """A file name as one line of the prompt: control, separator and direction characters are escaped, and so is
    the backslash, so two different names never look the same."""
    return "".join(c if c.isprintable() and c != "\\" else c.encode("unicode_escape").decode() for c in name)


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


def code_map(repo: str, ref: str, max_chars: int = MAX_CHARS, only: set[str] | None = None) -> str:
    """One line per file; Python files list their public names. Cut at max_chars. `only`: these files and no other."""
    # -z: names come as they are, NUL-separated, so an accented name is not quoted and the skip prefixes match
    names_out = _git(repo, "ls-tree", "-r", "-z", "--name-only", ref).decode("utf-8", "surrogateescape")
    files = [f for f in names_out.split("\0")
             if f and not f.startswith(SKIP_PREFIXES) and (only is None or f in only)]
    lines = []
    for f in files:
        line = shown(f)
        if f.endswith(".py") and not f.startswith("tests/") and "/tests/" not in f:
            names = _names(_git(repo, "show", f"{ref}:{f}").decode("utf-8", "replace"))
            lines.append(f"{line}: {'; '.join(names)}" if names else line)
        else:
            lines.append(line)
    text: list[str] = []
    used = 0
    for line in lines:
        if used + len(line) + 1 > max_chars:
            text.append(f"... and {len(lines) - len(text)} more files")
            break
        text.append(line)
        used += len(line) + 1
    return "\n".join(text) or "(empty)"
