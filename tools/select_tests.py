"""The test files a branch should run before a push: tools/select_tests.py --base origin/main

Run: python3 tools/select_tests.py [--base origin/main] [--head HEAD] [--repo DIR]

Prints one test file path per line, sorted, then one `unmapped: PATH` line per changed file no test was found for, then
one `dirty: PATH` line per uncommitted file. The changed files are `git diff --name-status -M BASE...HEAD` (a rename
counts as its old and its new path) plus the files changed in the working tree, tracked or untracked, because the
tests run on the working tree. A test file is selected when:
- it is itself a changed `tests/**/test_*.py` file that still exists;
- it imports a changed module of `src/`, `tools/` or a changed helper of `tests/` (`moshpit.x.y`, `from moshpit.x
  import y`, `from moshpit import x`; the module path is searched as text, so a patch("moshpit.x.y.f") string counts);
- its name is `test_<stem>.py` or `test_<stem>_*.py` (a name boundary, not a bare prefix) for the stem of
  a changed `src/` or `tools/` module;
- it names a changed non-Python file of `src/` or `tests/`, or a changed `scripts/*.sh`, by its file name (plain text).
Every changed file is mapped to at least one test or listed as `unmapped`. Docs (`docs/`, top-level `*.md`) and a
deleted test file need no test. Unmapped: ui/, conftest.py, pyproject, the lock, workflows, and any module no test
names. A changed module also selects the tests of the modules that import it directly (one level of transitive
selection); a test that reaches a changed module through two or more modules is left to CI.
Exit 0 always, unless git fails (exit 2).
"""

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Plan:
    selected: list[str]
    unmapped: list[str]
    dirty: list[str]


def _git_paths(repo: Path, args: list[str], failure: str) -> list[str]:
    """Paths from `git diff --name-status -M -z` (old and new path of a rename) or from `git ls-files -z`."""
    done = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip() or failure)
    fields = [f for f in done.stdout.split("\0") if f]
    if args[0] == "ls-files":
        return fields
    paths: list[str] = []
    i = 0
    while i < len(fields):
        count = 2 if fields[i][0] in "RC" else 1
        paths.extend(fields[i + 1 : i + 1 + count])
        i += 1 + count
    return paths


def changed_files(repo: Path, base: str, head: str) -> list[str]:
    return _git_paths(
        repo, ["diff", "--name-status", "-M", "-z", f"{base}...{head}"], f"git diff {base}...{head} failed"
    )


def dirty_files(repo: Path) -> list[str]:
    """Tracked files that differ from HEAD (index or working tree) and untracked files that are not ignored."""
    tracked = _git_paths(repo, ["diff", "--name-status", "-M", "-z", "HEAD"], "git diff HEAD failed")
    untracked = _git_paths(repo, ["ls-files", "--others", "--exclude-standard", "-z"], "git ls-files failed")
    return sorted(set(tracked) | set(untracked))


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


def _needs_no_test(path: str, test_set: set[str]) -> bool:
    p = Path(path)
    if p.parts[0] == "docs" or (len(p.parts) == 1 and p.suffix == ".md"):
        return True
    # a deleted test file: nothing left to run
    return p.parts[0] == "tests" and p.suffix == ".py" and p.name.startswith("test_") and path not in test_set


def build(repo: Path, changed: list[str], dirty: list[str]) -> Plan:
    tests = sorted(p.relative_to(repo).as_posix() for p in (repo / "tests").rglob("test_*.py"))
    test_set = set(tests)
    texts: dict[str, str] = {}

    def text(t: str) -> str:
        if t not in texts:
            texts[t] = (repo / t).read_text(encoding="utf-8", errors="replace")
        return texts[t]

    # Import chains for the transitive step: every non-test Python module under src/, tools/ and tests/, mapped
    # from its path to its dotted name. Built on first use, because only a changed Python module needs it.
    chain: dict[str, str] | None = None

    def chains() -> dict[str, str]:
        nonlocal chain
        if chain is None:
            built: dict[str, str] = {}
            for top in ("src", "tools", "tests"):
                root = repo / top
                if root.is_dir():
                    for p in root.rglob("*.py"):
                        rel = p.relative_to(repo).as_posix()
                        name = module_of(rel)
                        if name is not None:
                            built[rel] = name
            chain = built
        return chain

    def importers_of(module: str) -> set[str]:
        """Paths of the non-test modules that import `module` directly."""
        return {rel for rel, name in chains().items() if name != module and imports(text(rel), module)}

    def hits(path: str) -> set[str]:
        if path in test_set:
            return {path}
        p = Path(path)
        top = p.parts[0]
        if p.suffix == ".py" and top in ("src", "tools", "tests"):
            found: set[str] = set()
            module = module_of(path)
            stem = p.stem if top in ("src", "tools") and p.stem != "__init__" else None
            for t in tests:
                name = Path(t).name
                if stem and (name == f"test_{stem}.py" or name.startswith(f"test_{stem}_")):
                    found.add(t)
                elif module and imports(text(t), module):
                    found.add(t)
            # one level transitive: also the tests of the modules that import this one directly
            if module is not None:
                for rel in importers_of(module):
                    importer = chains()[rel]
                    for t in tests:
                        if imports(text(t), importer):
                            found.add(t)
            return found
        if (p.suffix != ".py" and top in ("src", "tests")) or (top == "scripts" and p.suffix == ".sh"):
            return {t for t in tests if p.name in text(t)}
        return set()

    chosen: set[str] = set()
    unmapped: list[str] = []
    for path in sorted(set(changed)):
        if _needs_no_test(path, test_set):
            continue
        found = hits(path)
        if not found:
            unmapped.append(path)
        chosen |= found
    return Plan(sorted(chosen), unmapped, dirty)


def select(repo: Path, changed: list[str]) -> list[str]:
    return build(repo, changed, []).selected


def plan(repo: Path, base: str, head: str = "HEAD") -> Plan:
    dirty = dirty_files(repo)
    return build(repo, sorted(set(changed_files(repo, base, head)) | set(dirty)), dirty)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--base", default="origin/main")
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--repo", default=".")
    args = ap.parse_args()
    repo = Path(args.repo).resolve()
    try:
        result = plan(repo, args.base, args.head)
    except RuntimeError as err:
        print(f"select_tests: {err}", file=sys.stderr)
        return 2
    for t in result.selected:
        print(t)
    for path in result.unmapped:
        print(f"unmapped: {path}")
    for path in result.dirty:
        print(f"dirty: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
