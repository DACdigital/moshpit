"""List the guards a branch adds under src/ that no related test notices: tools/guard_mutation.py --base origin/main

Run from the repo root: uv run python -m tools.guard_mutation [--base origin/main] [--repo .] [--pr N | --pr-body-file FILE]
     [--max-mutants 10] [--max-seconds 600]

For each guard line the branch adds under src/ (committed, uncommitted or untracked), the guard is removed in a scratch
copy and the related tests run. A guard no test fails without is listed and makes the check fail.

What counts as a guard (an explicit, small rule; a line must be added by the branch, or inside an added statement):
- a `raise` statement;
- an `assert` statement;
- an `if` with no `else` whose body is one `raise` or one `return` statement.
It misses: a guard in a longer if-body, `x or raise`-style expressions, `try/except` and `match` guards, a guard
only re-indented or moved (it is not an added line), and everything that is not Python (SQL, YAML, shell, ui/).

How a guard is removed: the `raise` or `assert` statement, or the body statement of the `if`, becomes `pass`. The
`if` condition still runs. The result is parsed again; if the removal does not parse, the guard is reported as
"cannot mutate", never as tested.

Which tests run: tools/select_tests.py picks them for the file the guard is in (tests that import it or name it).
No test selected: the guard is reported as NO TEST. Every mutant runs on its own, with `-x`, through scripts/test.sh;
the file is restored between mutants. Before a file's first mutant its tests run once on the unchanged copy: if they
fail there, the guards of that file are "cannot mutate" (a test that fails without the change would "catch" everything).

The scratch copy holds src, tests, tools, scripts, pyproject.toml and conftest.py (symlinks stay symlinks, nothing is
followed), plus a ui/dist link. It has no .venv and no .git. The tests run with the caller's virtualenv and
PYTHONPATH=<copy>/src first, and nothing is installed. If a guard's module does not import from inside the copy, the
guard is "cannot mutate: environment" (a skip, never a pass).

Caps: --max-mutants (env PREPUSH_MUTANT_MAX, default 10) and --max-seconds (env PREPUSH_MUTANT_SECONDS, default 600).
Guards beyond a cap are listed as "not checked", and the run is INCOMPLETE, not a pass.

Exemption: a PR body line `guard-mutation exempt: src/x.py: <guard text>: <reason>`. The guard text is the guard
statement with its whitespace collapsed to single spaces, cut at 100 characters, as the report shows it. A line
without a reason, or for another file or text, does not count.

Report lines start with `guard-mutation: `. Exit 0: every guard caught or exempt, or none added. Exit 1: a guard
survived or has no test. Exit 2: the tool could not run. Exit 3: nothing survived, but some guards were not checked.
"""

import argparse
import ast
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from tools import select_tests

DEFAULT_MAX_MUTANTS = 10
DEFAULT_MAX_SECONDS = 600
TEXT_LIMIT = 100
COPIED_DIRS = ("src", "tests", "tools", "scripts")
COPIED_FILES = ("pyproject.toml", "conftest.py")
NEWLINE = re.compile(r"\r\n|\r|\n")
EXEMPT_PREFIX = "guard-mutation exempt: "


class ToolError(Exception):
    pass


@dataclass(frozen=True)
class Guard:
    """One guard. `old` is the exact text at source[start:end] that becomes `pass`; `text` is the whole guard statement."""

    path: str
    line: int
    text: str
    start: int
    end: int
    old: str


def _line_starts(source: str) -> list[int]:
    return [0] + [m.end() for m in NEWLINE.finditer(source)]


def _offset(source: str, starts: list[int], line: int, col: int) -> int:
    """Character offset of an ast position. Columns are UTF-8 bytes of the line; lines split as Python splits them."""
    begin = starts[line - 1]
    stop = starts[line] if line < len(starts) else len(source)
    return begin + len(source[begin:stop].encode("utf-8")[:col].decode("utf-8", errors="ignore"))


def _collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()[:TEXT_LIMIT]


def find_guards(path: str, source: str, added: set[int]) -> list[Guard]:
    """The guards of `source` that touch an added line. Raises SyntaxError or ValueError when it does not parse."""
    tree = ast.parse(source)
    starts = _line_starts(source)

    def span(node: ast.stmt) -> tuple[int, int]:
        assert node.end_lineno is not None and node.end_col_offset is not None
        return (_offset(source, starts, node.lineno, node.col_offset),
                _offset(source, starts, node.end_lineno, node.end_col_offset))

    def touched(node: ast.stmt) -> bool:
        return any(n in added for n in range(node.lineno, (node.end_lineno or node.lineno) + 1))

    found: dict[int, Guard] = {}
    covered: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and not node.orelse and len(node.body) == 1 \
                and isinstance(node.body[0], ast.Raise | ast.Return) and touched(node):
            body = node.body[0]
            begin, end = span(body)
            whole = span(node)
            found[id(node)] = Guard(path, node.lineno, _collapse(source[whole[0]:whole[1]]), begin, end, source[begin:end])
            covered.add(id(body))
    for node in ast.walk(tree):
        if isinstance(node, ast.Raise | ast.Assert) and id(node) not in covered and touched(node):
            begin, end = span(node)
            found[id(node)] = Guard(path, node.lineno, _collapse(source[begin:end]), begin, end, source[begin:end])
    return sorted(found.values(), key=lambda g: g.start)


def mutate(source: str, guard: Guard) -> str | None:
    """`source` with the guard's statement replaced by `pass`, or None when the span does not match or the result does not parse."""
    if source[guard.start:guard.end] != guard.old:
        return None
    result = source[:guard.start] + "pass" + source[guard.end:]
    try:
        ast.parse(result)
    except (SyntaxError, ValueError):
        return None
    return result


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "--literal-pathspecs", "-c", "core.quotepath=off", *args], cwd=repo,
                          capture_output=True, check=False)
    if done.returncode != 0:
        raise ToolError(f"git {args[0]} failed (is the base ref there? run git fetch)")
    return done.stdout.decode("utf-8", errors="replace")  # a file name or line that is not UTF-8 must not stop the run


def added_lines(repo: Path, base: str) -> dict[str, set[int]]:
    """src/*.py files changed against the merge base, in the working tree, with their added line numbers."""
    mb = git(repo, "merge-base", base, "HEAD").strip()
    names = [n for n in git(repo, "diff", "--name-only", "-z", "--diff-filter=AMR", mb, "--", "src").split("\0") if n]
    untracked = {n for n in git(repo, "ls-files", "--others", "--exclude-standard", "-z", "--", "src").split("\0") if n}
    out: dict[str, set[int]] = {}
    for name in sorted(set(names) | untracked):
        if not name.endswith(".py"):
            continue
        if name in untracked:
            out[name] = set(range(1, 10**7))
            continue
        lines: set[int] = set()
        for hunk in re.finditer(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", git(repo, "diff", "-U0", mb, "--", name), re.MULTILINE):
            first, count = int(hunk.group(1)), int(hunk.group(2) or 1)
            lines.update(range(first, first + count))
        out[name] = lines
    return out


def read_body(args: argparse.Namespace) -> str:
    if args.pr_body_file:
        try:
            return Path(args.pr_body_file).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            raise ToolError("cannot read the pull request body file") from None
    if args.pr:
        done = subprocess.run(["gh", "pr", "view", args.pr, "--json", "body", "-q", ".body"], capture_output=True,
                              text=True, check=False)
        if done.returncode != 0:
            raise ToolError("gh pr view failed; no exemptions can be read")
        return done.stdout
    return ""


def exemption(body: str, guard: Guard) -> str | None:
    prefix = f"{EXEMPT_PREFIX}{guard.path}: {guard.text}:"
    for line in body.splitlines():
        line = line.strip()
        if line.startswith(prefix) and line[len(prefix):].strip():
            return line[len(prefix):].strip()
    return None


def run(cmd: list[str], cwd: Path, env: dict[str, str], seconds: float) -> int | None:
    """Exit code of the command, or None when it ran past `seconds` (its process group is killed)."""
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        return proc.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        return None


class Scratch:
    """A copy of what the tests need, and the way to run tests in it."""

    def __init__(self, repo: Path, root: Path) -> None:
        self.root = root
        for name in COPIED_DIRS:
            if (repo / name).is_dir():
                shutil.copytree(repo / name, root / name, symlinks=True,
                                ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "*.pyc"))
        for name in COPIED_FILES:
            if (repo / name).is_file():
                shutil.copy2(repo / name, root / name)
        if (repo / "ui" / "dist").is_dir():
            (root / "ui").mkdir()
            (root / "ui" / "dist").symlink_to(repo / "ui" / "dist")
        if not (root / "scripts" / "test.sh").is_file():
            raise ToolError("scripts/test.sh not found")
        self.env = dict(os.environ)
        self.env.pop("PYTHONHOME", None)
        self.env.update(PYTHONPATH=str(root / "src"), PYTHONDONTWRITEBYTECODE="1", UV_NO_SYNC="1", UV_OFFLINE="1",
                        UV_PROJECT_ENVIRONMENT=sys.prefix)

    def resolves_inside(self, module: str, seconds: float) -> bool:
        code = "import importlib, sys; print(getattr(importlib.import_module(sys.argv[1]), '__file__', None) or '')"
        try:
            done = subprocess.run([sys.executable, "-c", code, module], cwd=self.root, env=self.env, stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, check=False, timeout=max(seconds, 1))
        except subprocess.TimeoutExpired:
            return False
        where = done.stdout.strip()
        if done.returncode != 0 or not where:
            return False
        return Path(where).resolve().is_relative_to((self.root / "src").resolve())

    def tests(self, files: list[str], seconds: float) -> int | None:
        # -n 0, whatever TEST_SH_WORKERS says: with workers, -x ends a failing run with 2 (interrupted), not 1.
        cmd = [str(self.root / "scripts" / "test.sh"), *files, "-n", "0", "-x", "-q", "-p", "no:cacheprovider",
               f"--basetemp={self.root / 'pt'}"]
        return run(cmd, self.root, self.env, seconds)


def module_of(path: str) -> str:
    return Path(path).relative_to("src").parts[0].removesuffix(".py")


def check(repo: Path, base: str, body: str, max_mutants: int, max_seconds: float,
          now: Callable[[], float] = time.monotonic) -> int:  # noqa: TID251  the time cap is real elapsed time
    deadline = now() + max_seconds
    remaining = lambda: deadline - now()  # noqa: E731
    out: list[str] = []
    guards: list[Guard] = []
    sources: dict[str, bytes] = {}
    incomplete = 0

    def say(word: str, where: str, text: str = "", why: str = "") -> None:
        out.append(f"guard-mutation: {word} {where}" + (f" `{text}`" if text else "") + (f": {why}" if why else ""))
        print(out[-1])

    print(f"guard-mutation: base {base}")
    for path, lines in added_lines(repo, base).items():
        file = repo / path
        if file.is_symlink() or not file.is_file():
            say("cannot mutate", path, why="not a regular file")
            incomplete += 1
            continue
        try:
            data = file.read_bytes()
        except OSError:
            say("cannot mutate", path, why="cannot be read")
            incomplete += 1
            continue
        try:
            source = data.decode("utf-8")
        except UnicodeDecodeError:
            say("cannot mutate", path, why="not UTF-8")
            incomplete += 1
            continue
        try:
            found = find_guards(path, source, lines)
        except (SyntaxError, ValueError):
            say("cannot mutate", path, why="does not parse")
            incomplete += 1
            continue
        sources[path] = data
        guards.extend(found)

    if not guards and not incomplete:
        print("guard-mutation: PASS: no guard added under src/")
        return 0

    survivors = 0
    caught = 0
    exempt = 0
    mutants = 0
    with tempfile.TemporaryDirectory(prefix="guard-mutation-", dir=os.environ.get("PREPUSH_TMP_BASE") or None) as tmp:
        scratch = Scratch(repo, Path(tmp)) if guards else None
        selected: dict[str, list[str]] = {}
        baseline: dict[str, str | None] = {}  # path -> why the unchanged copy is unusable, or None when it is fine
        environment: dict[str, bool] = {}

        def survived(guard: Guard, word: str, why: str) -> None:
            nonlocal survivors, exempt
            reason = exemption(body, guard)
            if reason is None:
                survivors += 1
                say(word, f"{guard.path}:{guard.line}", guard.text, why)
            else:
                exempt += 1
                say("exempt", f"{guard.path}:{guard.line}", guard.text, reason)

        for guard in guards:
            assert scratch is not None
            where = f"{guard.path}:{guard.line}"
            module = module_of(guard.path)
            if module not in environment:
                environment[module] = scratch.resolves_inside(module, max(remaining(), 1))
            if not environment[module]:
                say("cannot mutate", where, guard.text, "environment")
                incomplete += 1
                continue
            if mutants >= max_mutants:
                say(f"not checked (cap of {max_mutants} mutants)", where, guard.text)
                incomplete += 1
                continue
            if remaining() <= 0:
                say("not checked (time cap)", where, guard.text)
                incomplete += 1
                continue
            if guard.path not in selected:
                selected[guard.path] = select_tests.select(repo, [guard.path])
            tests = selected[guard.path]
            if not tests:
                survived(guard, "NO TEST", "no related test file")
                continue
            if guard.path not in baseline:
                code = scratch.tests(tests, remaining())
                baseline[guard.path] = None if code == 0 else "tests fail in the copy before any change"
            if baseline[guard.path] is not None:
                say("cannot mutate", where, guard.text, baseline[guard.path] or "")
                incomplete += 1
                continue
            original = sources[guard.path].decode("utf-8")
            mutated = mutate(original, guard)
            if mutated is None:
                say("cannot mutate", where, guard.text, "the removal does not parse")
                incomplete += 1
                continue
            target = scratch.root / guard.path
            mutants += 1
            try:
                target.write_bytes(mutated.encode("utf-8"))
                code = scratch.tests(tests, remaining())
            finally:
                target.write_bytes(sources[guard.path])
            if code is None:
                say("not checked (time cap)", where, guard.text, "the test run was cut off")
                incomplete += 1
            elif code == 1:
                caught += 1
                say("caught", where, guard.text)
            elif code == 0:
                survived(guard, "SURVIVED", "no related test fails without it")
            else:
                say("cannot mutate", where, guard.text, f"the test run ended with exit code {code}")
                incomplete += 1

    detail = f"{caught} caught, {exempt} exempt, {survivors} survived, {incomplete} not checked"
    if survivors:
        print(f"guard-mutation: FAIL {detail}. Add a test that fails without the guard, or an exemption line in the PR "
              f"body: {EXEMPT_PREFIX}<file>: <guard text>: <reason>")
        return 1
    if incomplete:
        print(f"guard-mutation: INCOMPLETE {detail}; CI does not run this check, so say so in the PR")
        return 3
    print(f"guard-mutation: PASS {detail}")
    return 0


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        raise ToolError(f"{name} must be a whole number") from None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--base", default="origin/main")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--pr", help="pull request number; its body is read with gh pr view")
    ap.add_argument("--pr-body-file", help="read the pull request body from this file")
    ap.add_argument("--max-mutants", type=int)
    ap.add_argument("--max-seconds", type=float)
    args = ap.parse_args(argv)
    try:
        max_mutants = args.max_mutants if args.max_mutants is not None else _int_env("PREPUSH_MUTANT_MAX", DEFAULT_MAX_MUTANTS)
        max_seconds = args.max_seconds if args.max_seconds is not None else _int_env("PREPUSH_MUTANT_SECONDS", DEFAULT_MAX_SECONDS)
        return check(Path(args.repo).resolve(), args.base, read_body(args), max_mutants, max_seconds)
    except ToolError as err:
        print(f"guard-mutation: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
