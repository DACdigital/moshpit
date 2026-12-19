"""The test files a branch should run before a push: tools/select_tests.py --base origin/main

Run: python3 tools/select_tests.py [--base origin/main] [--head HEAD] [--repo DIR]

Prints one test file path per line, sorted. The changed files are `git diff --name-only BASE...HEAD`. A test file is
selected when:
- it is itself a changed `tests/**/test_*.py` file that still exists;
- it imports a changed module of `src/`, `tools/` or a changed helper of `tests/` (`moshpit.x.y`, `from moshpit.x
  import y`, `from moshpit import x`; the module path is searched as text, so a patch("moshpit.x.y.f") string counts);
- its name is `test_<stem>*.py` for the stem of a changed `src/` or `tools/` module.
A docs-only change selects nothing. A changed conftest.py or a changed non-Python file (pyproject, lock) selects
nothing by itself: CI runs the full suite for those. Exit 0 always, unless git fails (exit 2).
"""

import argparse
import re
import subprocess
import sys
from pathlib import Path


def changed_files(repo: Path, base: str, head: str) -> list[str]:
    done = subprocess.run(
        ["git", "diff", "--name-only", f"{base}...{head}"], cwd=repo, capture_output=True, text=True, check=False
    )
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip() or f"git diff {base}...{head} failed")
    return [line for line in done.stdout.splitlines() if line]


def module_of(path: str) -> str | None:
    """The dotted module of a changed Python file, or None when it is not a module we select by."""
    p = Path(path)
    if p.suffix != ".py":
        return None
    parts = list(p.with_suffix("").parts)
    if parts[0] == "src":
        parts = parts[1:]
    elif parts[0] == "tests":
        if p.name == "conftest.py" or p.name.startswith("test_"):
            return None
    elif parts[0] != "tools":
        return None
    if not parts:
        return None
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) if parts else None


def imports(text: str, module: str) -> bool:
    if re.search(rf"(?<![\w.]){re.escape(module)}(?![\w])", text):
        return True
    if "." not in module:
        return False
    parent, name = module.rsplit(".", 1)
    for m in re.finditer(rf"from\s+{re.escape(parent)}\s+import\s*(\([^)]*\)|[^\n]*)", text):
        if re.search(rf"\b{re.escape(name)}\b", m.group(1)):
            return True
    return False


def select(repo: Path, changed: list[str]) -> list[str]:
    tests = sorted(p.relative_to(repo).as_posix() for p in (repo / "tests").rglob("test_*.py"))
    chosen = {c for c in changed if c in tests}
    modules = [m for m in (module_of(c) for c in changed) if m]
    stems = [
        Path(c).stem for c in changed
        if c.endswith(".py") and c.split("/")[0] in ("src", "tools") and Path(c).stem != "__init__"
    ]
    for t in tests:
        if t in chosen:
            continue
        name = Path(t).name
        if any(name.startswith(f"test_{s}") for s in stems):
            chosen.add(t)
            continue
        if modules:
            text = (repo / t).read_text(encoding="utf-8", errors="replace")
            if any(imports(text, m) for m in modules):
                chosen.add(t)
    return sorted(chosen)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--base", default="origin/main")
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--repo", default=".")
    args = ap.parse_args()
    repo = Path(args.repo).resolve()
    try:
        changed = changed_files(repo, args.base, args.head)
    except RuntimeError as err:
        print(f"select_tests: {err}", file=sys.stderr)
        return 2
    for t in select(repo, changed):
        print(t)
    return 0


if __name__ == "__main__":
    sys.exit(main())
