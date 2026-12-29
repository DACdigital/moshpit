"""List the guards a branch adds under src/ that no related test notices: tools/guard_mutation.py --base origin/main

Run from the repo root: uv run python -m tools.guard_mutation [--base origin/main] [--repo .] [--pr N | --pr-body-file FILE]
     [--max-mutants 10] [--max-seconds 600] [--part K/N] [--guard-path FILE [--guard-text TEXT]]

For each guard line the branch adds under src/ (committed, uncommitted or untracked), the guard is removed in a scratch
copy and the related tests run. A guard no test fails without is listed and makes the check fail. Added lines are found
by comparing each file with its content at the merge base (under its old name when it was moved).

What counts as a guard (an explicit, small rule; a line must be added by the branch, or inside an added statement):
- a `raise` statement;
- an `assert` statement;
- an `if` with no `else` whose body is one `raise` or one `return` statement.
It misses: a guard in a longer if-body, `x or raise`-style expressions, `try/except` and `match` guards, and
everything that is not Python (SQL, YAML, shell, ui/).

How a guard is removed: the `raise` or `assert` statement, or the body statement of the `if`, becomes `pass`. The
`if` condition still runs. The result is parsed again; if the removal does not parse, the guard is reported as
"cannot mutate", never as tested.

Which tests run, nearest first, stopping at the first failure: the test functions the branch adds or changes, then
tests/test_<module>.py of the guard's file (and tests/test_<module>_*.py), then the other files tools/select_tests.py
picks (tests that import the guard's file or name it). Of those other files FAR_CAP run: first the ones that mention
the guard's function or class most (for a private function, also the functions of its module that call it), then others
up to the cap (with GUARD_MUTATION_ALL_FILES=1, the nightly run, all of them run in that order). When none mentions any,
all of them run. When files were left out and no test failed, the guard is "not
checked (files left out)", not surviving: a left-out file may be its test. No test at all: the guard is reported as NO TEST. Every mutant
runs on its own through scripts/test.sh; the file is restored between mutants. A failed test counts only if it passes
in the same run on the unchanged copy (same files, same order); if it does not, the guard is "cannot mutate". The
changed tests run first for every guard, so they may only add a catch: any other end of theirs is left to the later
files. There is no run of all the tests before the first mutant. A test that ran into its time limit (a mutant that hangs) catches
nothing: the guard is "not checked".

The scratch copy holds every tracked file and every untracked file git does not ignore (symlinks stay symlinks, nothing
is followed), plus a ui/dist link. It has no .venv and no .git. The tests run with the caller's virtualenv and
PYTHONPATH=<copy>/src first, and nothing is installed. If a guard's module does not import from inside the copy, the
guard is "cannot mutate: environment" (a skip, never a pass).

Parts: the nightly CI run (tools/guard_nightly.py) splits the work into jobs. --part K/N checks every Nth guard, from the Kth: the N parts together take each guard exactly once. The caps are
per run, so per part.

Caps: --max-mutants (env PREPUSH_MUTANT_MAX, default 10) and --max-seconds (env PREPUSH_MUTANT_SECONDS, default 600).
Guards beyond a cap are listed as "not checked", and the run is INCOMPLETE, not a pass. SIGTERM, SIGINT and SIGHUP
kill the running tests and remove the copy.

One guard: --guard-path (and --guard-text) checks that guard wherever it is now, whatever the branch added; the nightly
run retries with it, and with --tests-of the commit that added it, so that its own tests still run first. A guard that
is not there is reported as `gone`.

Exemption: a PR body line `guard-mutation exempt: src/x.py: <guard text>: <reason>`. The guard text is the guard
statement with its whitespace collapsed to single spaces, cut at 100 characters, as the report shows it. A line
without a reason, or for another file or text, does not count. One line covers every guard with that text in that file.

Report lines start with `guard-mutation: `. Exit 0: every guard caught or exempt, or none added. Exit 1: a guard
survived or has no test. Exit 2: the tool could not run. Exit 3: nothing survived, but some guards were not checked.
"""

import argparse
import ast
import difflib
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from tools import fail_to_pass, select_tests, tmpfolder

DEFAULT_MAX_MUTANTS = 10
DEFAULT_MAX_SECONDS = 600
TEXT_LIMIT = 100
NEWLINE = re.compile(r"\r\n|\r|\n")
EXEMPT_PREFIX = "guard-mutation exempt: "
TIMEOUT_MARK = "from pytest-timeout"  # in the message of a test that pytest-timeout cut off
TIME_CAP = "not checked (time cap)"
FAR_CAP = 12  # test files run for a guard besides the changed tests and the module's own files
ALL_FILES_ENV = "GUARD_MUTATION_ALL_FILES"  # 1: no FAR_CAP (the nightly run; an older copy of this tool ignores it)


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


def git(repo: Path, *args: str) -> bytes:
    done = subprocess.run(["git", "--literal-pathspecs", *args], cwd=repo, capture_output=True, check=False)
    if done.returncode != 0:
        raise ToolError(f"git {args[0]} failed (is the base ref there? run git fetch)")
    return done.stdout


def nul_fields(out: bytes) -> list[str]:
    """The fields of `git ... -z` output. A name that is not UTF-8 keeps its bytes, so it still opens."""
    return [os.fsdecode(f) for f in out.split(b"\0") if f]


def work_files(repo: Path, *paths: str) -> list[str]:
    """Every tracked file and every untracked file git does not ignore."""
    out = git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *paths)
    return sorted(set(nul_fields(out)))


def _lines(data: bytes) -> list[str]:
    return NEWLINE.split(data.decode("utf-8", errors="replace"))


def moved_from(repo: Path, gone: dict[str, str], new: list[str]) -> dict[str, str]:
    """new path -> the path it was moved from: at least half alike, the closest pairs first, each used once.

    Compared here and not by git, which does not know about a move that is not staged.
    """
    old_lines = {name: _lines(git(repo, "cat-file", "blob", blob)) for name, blob in gone.items()}
    pairs: list[tuple[float, str, str]] = []
    for name in new:
        file = repo / name
        try:
            if not old_lines or file.is_symlink() or not file.is_file():
                continue
            lines = _lines(file.read_bytes())
        except OSError:
            continue  # added_lines names it
        for old, previous in old_lines.items():
            matcher = difflib.SequenceMatcher(a=previous, b=lines, autojunk=False)
            if matcher.quick_ratio() >= 0.5 and (ratio := matcher.ratio()) >= 0.5:
                pairs.append((ratio, name, old))
    found: dict[str, str] = {}
    for _, name, old in sorted(pairs, key=lambda p: (-p[0], p[1], p[2])):
        if name not in found and old not in found.values():
            found[name] = old
    return found


def added_lines(repo: Path, base: str) -> dict[str, set[int]]:
    """src/*.py files that differ from the merge base, in the working tree, with their added line numbers.

    The two contents are compared here: no `git diff` output is read, so no diff setting of the user can hide a line.
    """
    mb = git(repo, "merge-base", base, "HEAD").decode().strip()
    before: dict[str, tuple[str, str]] = {}  # path at the merge base -> (mode, blob)
    for entry in nul_fields(git(repo, "ls-tree", "-r", "-z", mb, "--", "src")):
        meta, name = entry.split("\t", 1)
        mode, _, blob = meta.split()
        before[name] = (mode, blob)
    present = [name for name in work_files(repo, "src") if os.path.lexists(repo / name)]  # the rest is deleted
    old_name = moved_from(repo, {n: blob for n, (_, blob) in before.items() if n not in present},
                          [n for n in present if n not in before and n.endswith(".py")])

    out: dict[str, set[int]] = {}
    for name in present:
        file = repo / name
        if not name.endswith(".py"):
            continue
        known = before.get(old_name.get(name, name))
        old = git(repo, "cat-file", "blob", known[1]) if known else None
        try:
            if file.is_symlink():
                if known and known[0] == "120000" and os.fsencode(os.readlink(file)) == old:
                    continue
                new = None
            else:
                new = file.read_bytes() if file.is_file() else None
        except OSError:
            new = None
        if new is None:  # cannot be read as a file: check() names it
            out[name] = set()
        elif old is None:
            out[name] = set(range(1, len(_lines(new)) + 1))
        elif new != old:
            matcher = difflib.SequenceMatcher(a=_lines(old), b=_lines(new), autojunk=False)
            out[name] = {n + 1 for tag, _, _, j1, j2 in matcher.get_opcodes() if tag in ("insert", "replace")
                         for n in range(j1, j2)}
    return out


def changed_tests(repo: Path, base: str) -> list[str]:
    """Node ids of the test functions added or changed since the merge base, in the working tree."""
    mb = git(repo, "merge-base", base, "HEAD").decode().strip()
    ids: list[str] = []
    for name in work_files(repo, "tests"):
        file = repo / name
        if not (Path(name).name.startswith("test_") and name.endswith(".py")) or file.is_symlink() or not file.is_file():
            continue
        try:
            now = fail_to_pass.test_functions(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue  # it still runs with the related files, where a broken file is reported
        before = fail_to_pass.test_functions(fail_to_pass.show(repo, mb, name))
        ids += [f"{name}::{test}" for test, dump in now.items() if before.get(test) != dump]
    return ids


def tests_of(repo: Path, commit: str) -> list[str]:
    """Node ids of the test functions `commit` added or changed, against its first parent, that are still there."""
    spec = git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{commit}^{{commit}}").decode().strip()
    changed = git(repo, "diff", "-z", "--name-only", "--no-renames", f"{spec}^1", spec, "--", "tests")
    ids: list[str] = []
    for name in nul_fields(changed):
        file = repo / name
        if not (Path(name).name.startswith("test_") and name.endswith(".py")) or file.is_symlink() or not file.is_file():
            continue
        try:
            now = fail_to_pass.test_functions(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        then = fail_to_pass.test_functions(fail_to_pass.show(repo, spec, name))
        before = fail_to_pass.test_functions(fail_to_pass.show(repo, f"{spec}^1", name))
        ids += [f"{name}::{test}" for test, dump in then.items() if before.get(test) != dump and test in now]
    return ids


def names_near(source: str, line: int) -> set[str]:
    """The names a test of the guard at `line` is likely to use: its function and class, and, while a function is
    private, the functions of the module that use it."""
    functions: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    names: set[str] = set()
    inner: ast.FunctionDef | ast.AsyncFunctionDef | None = None
    for node in ast.walk(ast.parse(source)):  # outer before inner
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        holds = node.lineno <= line <= (node.end_lineno or node.lineno)
        if isinstance(node, ast.ClassDef):
            if holds:
                names.add(node.name)
            continue
        functions.append(node)
        if holds:
            inner = node
    todo = [inner.name] if inner else []
    while todo:
        name = todo.pop()
        if name in names:
            continue
        names.add(name)
        if name.startswith("_"):
            todo += [f.name for f in functions if any(
                (isinstance(n, ast.Name) and n.id == name) or (isinstance(n, ast.Attribute) and n.attr == name)
                for n in ast.walk(f))]
    return {n for n in names if not n.startswith("__")}


def narrow(files: list[str], names: set[str], read: Callable[[str], str], all_files: bool = False) -> list[str]:
    """FAR_CAP of `files`: those that mention the most of `names`, then mention them most often, then the others in
    their order. All of them when they are few, or when none mentions any. With `all_files` none is cut."""
    if not names or (len(files) <= FAR_CAP and not all_files):
        return files
    word = re.compile(rf"\b(?:{'|'.join(map(re.escape, sorted(names)))})\b")
    found = {f: word.findall(read(f)) for f in files}
    ranked = sorted((f for f in files if found[f]), key=lambda f: (-len(set(found[f])), -len(found[f]), f))
    return (ranked + [f for f in files if not found[f]])[:None if all_files else FAR_CAP] if ranked else files


def stages(path: str, changed: list[str], related: list[str], names: set[str],
           read: Callable[[str], str], all_files: bool = False) -> tuple[list[list[str]], str]:
    """(what to run for a guard of `path`, nearest first: the changed tests, the module's own files, the rest; which
    part of the rest runs when not all of it does)."""
    stem = Path(path).stem
    own = [f for f in related if Path(f).name == f"test_{stem}.py" or Path(f).name.startswith(f"test_{stem}_")]
    far = [f for f in related if f not in own]
    near = narrow(far, names, read, all_files)
    note = f"{len(near)} of the {len(far)} further test files" if len(near) < len(far) else ""
    return [group for group in (changed, own, near) if group], note


def read_body(args: argparse.Namespace) -> str:
    if args.pr_body_file:
        try:
            return Path(args.pr_body_file).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            raise ToolError("cannot read the pull request body file") from None
    if args.pr:
        done = subprocess.run(["gh", "pr", "view", args.pr, "--json", "body", "-q", ".body"], capture_output=True,
                              encoding="utf-8", errors="replace", check=False)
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
        return None
    finally:  # still running: the time ran out, or the tool is being stopped
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()


@contextmanager
def stoppable() -> Iterator[None]:
    """A signal that stops the tool becomes SystemExit, so the test run is killed and the scratch copy removed."""
    signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)

    def stop(signum: int, _frame: object) -> None:
        for other in signals:
            signal.signal(other, signal.SIG_IGN)  # a second signal must not cut the cleanup short
        raise SystemExit(128 + signum)

    previous = {s: signal.signal(s, stop) for s in signals}
    try:
        yield
    finally:
        for s, handler in previous.items():
            signal.signal(s, handler)


class Scratch:
    """A copy of what the tests need, and the way to run tests in it."""

    def __init__(self, repo: Path, root: Path) -> None:
        self.root = root
        for name in work_files(repo):
            self._copy(repo / name, root / name)
        if (repo / "ui" / "dist").is_dir():  # built, so ignored by git; the UI tests read it
            (root / "ui").mkdir(exist_ok=True)
            (root / "ui" / "dist").symlink_to(repo / "ui" / "dist")
        if not (root / "scripts" / "test.sh").is_file():
            raise ToolError("scripts/test.sh not found")
        self.env = dict(os.environ)
        self.env.pop("PYTHONHOME", None)
        self.env.pop(ALL_FILES_ENV, None)  # for this run, not for the repo's own tests of this tool
        self.env.update(PYTHONPATH=str(root / "src"), PYTHONDONTWRITEBYTECODE="1", UV_NO_SYNC="1", UV_OFFLINE="1",
                        UV_PROJECT_ENVIRONMENT=sys.prefix)

    def _copy(self, source: Path, target: Path) -> None:
        """One file or symlink. Nothing is followed, and nothing is written outside the copy."""
        try:
            # realpath, not resolve: a symlink loop must not raise
            if not Path(os.path.realpath(target.parent)).is_relative_to(os.path.realpath(self.root)):
                return  # a folder that became a symlink: nothing is made or written through it
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_symlink():
                target.symlink_to(os.readlink(source))
            elif source.is_file():
                shutil.copy2(source, target)
        except OSError:
            pass  # unreadable: a test that needs it fails before any change, which is reported

    def resolves_inside(self, module: str, seconds: float) -> bool | None:
        """Does `module` import from the copy? None when the time ran out first."""
        # bytes both ways: what a child prints, and how text is decoded, depend on the locale
        code = ("import importlib, os, sys; "
                "where = getattr(importlib.import_module(sys.argv[1]), '__file__', None) or ''; "
                "sys.stdout.buffer.write(os.fsencode(where))")
        try:
            done = subprocess.run([sys.executable, "-c", code, module], cwd=self.root, env=self.env, stdin=subprocess.DEVNULL,
                                  capture_output=True, check=False, timeout=max(seconds, 1))
        except subprocess.TimeoutExpired:
            return None
        where = os.fsdecode(done.stdout)
        if done.returncode != 0 or not where:
            return False
        return Path(where).resolve().is_relative_to((self.root / "src").resolve())

    def tests(self, what: list[str], seconds: float) -> tuple[int | None, str, str]:
        """Run test files or node ids to the first failure: (exit code or None when cut off, the failed node id,
        its failure text)."""
        report = self.root / "result.xml"
        report.unlink(missing_ok=True)
        # -n 0, whatever TEST_SH_WORKERS says: with workers, -x ends a failing run with 2 (interrupted), not 1.
        cmd = [str(self.root / "scripts" / "test.sh"), *what, "-n", "0", "-x", "-q", "-p", "no:cacheprovider",
               f"--basetemp={self.root / 'pt'}", f"--junitxml={report}"]
        code = run(cmd, self.root, self.env, seconds)
        return (code, *first_failure(report)) if code == 1 else (code, "", "")


def case_name(case: ET.Element) -> str:
    """The node id of a junit test case, its parameters included: each parameter is a test of its own."""
    name = case.get("name", "")
    return fail_to_pass.case_to_id(case.get("classname", ""), name) + name[len(name.split("[")[0]):]


def first_failure(report: Path) -> tuple[str, str]:
    """(node id, message) of the first failed test in a junit report; ("", "") when there is none to read."""
    try:
        cases = ET.parse(report).getroot().iter("testcase")
        for case in cases:
            bad = case.find("failure")
            if bad is None:
                bad = case.find("error")
            if bad is not None and case.get("classname"):
                return case_name(case), (bad.get("message") or "") + (bad.text or "")
    except (OSError, ET.ParseError):
        pass
    return "", ""


def passed_tests(report: Path) -> set[str]:
    """Node ids a junit report shows as run and neither failed, broken nor skipped; empty when there is none to read."""
    try:
        return {case_name(case) for case in ET.parse(report).getroot().iter("testcase")
                if all(case.find(tag) is None for tag in ("failure", "error", "skipped"))}
    except (OSError, ET.ParseError):
        return set()


def tests_run(report: Path) -> int:
    """How many tests a junit report shows as run; 0 when there is none to read (a run that was cut off)."""
    try:
        return sum(case.find("skipped") is None for case in ET.parse(report).getroot().iter("testcase"))
    except (OSError, ET.ParseError):
        return 0


def module_of(path: str) -> str:
    return Path(path).relative_to("src").parts[0].removesuffix(".py")


def collect(repo: Path, base: str, say: Callable[..., None]) -> tuple[list[Guard], dict[str, bytes], int]:
    """(the guards the branch adds, the content of their files, how many files could not be searched)."""
    return search(repo, dict(added_lines(repo, base)), say)


def named(repo: Path, path: str, text: str, say: Callable[..., None]) -> tuple[list[Guard], dict[str, bytes], int]:
    """As collect, for the guards of `path` whose statement is `text`, whenever they were added; all of the file's with
    no `text`. A guard that is not there any more is said to be `gone`."""
    if path not in work_files(repo, "src") or not os.path.lexists(repo / path):
        say("gone", path, text)
        return [], {}, 0
    guards, sources, incomplete = search(repo, {path: None}, say)
    if text:
        guards = [g for g in guards if g.text == text]
    if not guards and not incomplete:
        say("gone", path, text)
    return guards, sources, incomplete


def search(repo: Path, wanted: dict[str, set[int] | None],
           say: Callable[..., None]) -> tuple[list[Guard], dict[str, bytes], int]:
    """The guards that touch a wanted line (None: any line) of each file, as collect returns them."""
    guards: list[Guard] = []
    sources: dict[str, bytes] = {}
    incomplete = 0
    for path, lines in wanted.items():
        file = repo / path
        if os.path.realpath(file) != str(file) or not file.is_file():  # itself or a folder above it is a symlink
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
            found = find_guards(path, source, set(range(1, len(_lines(data)) + 1)) if lines is None else lines)
        except (SyntaxError, ValueError):
            say("cannot mutate", path, why="does not parse")
            incomplete += 1
            continue
        sources[path] = data
        guards.extend(found)
    return guards, sources, incomplete


def parse_part(value: str) -> tuple[int, int]:
    k, _, n = value.partition("/")
    if not (k.isdecimal() and n.isdecimal() and 1 <= int(k) <= int(n)):
        raise ToolError("--part wants K/N with 1 <= K <= N")
    return int(k), int(n)


def check(repo: Path, base: str, body: str, max_mutants: int, max_seconds: float,
          now: Callable[[], float] = time.monotonic,  # noqa: TID251  the time cap is real elapsed time
          part: tuple[int, int] = (1, 1), only: tuple[str, str] | None = None, first: str = "") -> int:
    deadline = now() + max_seconds
    remaining = lambda: deadline - now()  # noqa: E731
    started: float | None = None  # when the current guard was taken up; None outside the guard loop
    ran = 0  # tests run without the current guard

    def printable(line: str) -> str:
        return line.encode("utf-8", errors="replace").decode("utf-8")  # a name that is not UTF-8 still prints

    def say(word: str, where: str, text: str = "", why: str = "") -> None:
        line = f"guard-mutation: {word} {where}" + (f" `{text}`" if text else "") + (f": {why}" if why else "")
        print(printable(line))
        if started is not None:  # flushed: in a run that is killed later, this is already written
            print(printable(f"settled: {word} {where}, {now() - started:.0f} s, {ran} tests"), flush=True)

    print(f"guard-mutation: base {base}")
    guards, sources, incomplete = collect(repo, base, say) if only is None else named(repo, *only, say)

    if not guards and not incomplete:
        print("guard-mutation: PASS: no guard added under src/")
        return 0
    k, n = part
    if n > 1:
        print(f"guard-mutation: part {k} of {n} of {len(guards)} guards")
        guards = guards[k - 1::n]

    survivors = 0
    caught = 0
    exempt = 0
    mutants = 0
    with tmpfolder.folder() as tmp:
        (tmp / "g").mkdir()
        scratch = Scratch(repo, tmp / "g") if guards else None
        selected: dict[str, list[str]] = {}
        changed = (tests_of(repo, first) if first else changed_tests(repo, base)) if guards else []
        unchanged: dict[tuple[str, ...], set[str]] = {}  # test run -> the tests that pass in it on the unchanged copy
        environment: dict[str, bool | None] = {}

        def survived(guard: Guard, word: str, why: str) -> None:
            nonlocal survivors, exempt
            reason = exemption(body, guard)
            if reason is None:
                survivors += 1
                say(word, f"{guard.path}:{guard.line}", guard.text, why)
            else:
                exempt += 1
                say("exempt", f"{guard.path}:{guard.line}", guard.text, reason)

        def judge(scratch: Scratch, path: str, mutated: str, group: list[str]) -> tuple[str, str] | None:
            """What `group` says about the guard that `mutated` lacks: None when nothing failed, else (word, why).
            "caught" only when the failed test passes in the same run, in the same order, on the unchanged copy: a test
            can fail because of what an earlier one left behind."""
            nonlocal ran
            target = scratch.root / path
            try:
                target.write_bytes(mutated.encode("utf-8"))
                code, node, message = scratch.tests(group, remaining())
                ran += tests_run(scratch.root / "result.xml")
            finally:
                target.write_bytes(sources[path])
            if code is None:
                return TIME_CAP, "the test run was cut off"
            if code in (0, 5):  # 5: the files of this group hold no test
                return None
            if code != 1 or not node:
                return "cannot mutate", f"the test run ended with exit code {code}"
            if TIMEOUT_MARK in message:
                return "not checked (hang)", f"{node} ran into its time limit"
            file = node.split("::")[0]
            same = tuple(group[:group.index(file) + 1] if file in group else group)  # files after it never ran
            if same not in unchanged:
                if scratch.tests(list(same), remaining())[0] is None:
                    return TIME_CAP, f"{node} did not finish on the unchanged copy"
                unchanged[same] = passed_tests(scratch.root / "result.xml")
            if node in unchanged[same]:
                return "caught", ""
            return "cannot mutate", f"tests fail in the copy before any change: {node}"

        for guard in guards:
            assert scratch is not None
            started, ran = now(), 0
            where = f"{guard.path}:{guard.line}"
            module = module_of(guard.path)
            if module not in environment:
                environment[module] = scratch.resolves_inside(module, max(remaining(), 1))
            if environment[module] is None:
                say("not checked (time cap)", where, guard.text)
                incomplete += 1
                continue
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
            original = sources[guard.path].decode("utf-8")
            groups, left_out = stages(guard.path, changed, selected[guard.path], names_near(original, guard.line),
                                      lambda f: (repo / f).read_text(encoding="utf-8", errors="replace"),
                                      os.environ.get(ALL_FILES_ENV) == "1")
            if not groups:
                survived(guard, "NO TEST", "no related test file")
                continue
            mutated = mutate(original, guard)
            if mutated is None:
                say("cannot mutate", where, guard.text, "the removal does not parse")
                incomplete += 1
                continue
            mutants += 1
            verdict: tuple[str, str] | None = None
            for group in groups:
                found = judge(scratch, guard.path, mutated, group)
                # the changed tests run whatever the guard is, so they may only add a catch (or use up the time)
                if found is None or (group is changed and found[0] not in ("caught", TIME_CAP)):
                    continue
                verdict = found
                break
            if verdict is None and left_out and exemption(body, guard) is None:
                say("not checked (files left out)", where, guard.text, f"no test fails among {left_out}; if an existing "
                    "test covers it, name that test in the exemption line, else add a test in this pull request")
                incomplete += 1
            elif verdict is None:
                survived(guard, "SURVIVED", "no related test fails without it")
            elif verdict[0] == "caught":
                caught += 1
                say("caught", where, guard.text)
            else:
                say(verdict[0], where, guard.text, verdict[1])
                incomplete += 1

    detail = f"{caught} caught, {exempt} exempt, {survivors} survived, {incomplete} not checked"
    if survivors:
        print(f"guard-mutation: FAIL {detail}. Add a test that fails without the guard, or an exemption line in the PR "
              f"body: {EXEMPT_PREFIX}<file>: <guard text>: <reason>")
        return 1
    if incomplete:
        print(f"guard-mutation: INCOMPLETE {detail}; the guards listed as not checked need a look by hand. For files left "
              f"out, the exemption line in the PR body is: {EXEMPT_PREFIX}<file>: <guard text>: <reason>")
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
    ap.add_argument("--part", default="1/1", metavar="K/N", help="check part K of N parts of the guards")
    ap.add_argument("--guard-path", help="check the guards of this file, not what the branch adds (with --guard-text)")
    ap.add_argument("--guard-text", default="", help="the guard statement, as the report shows it; empty: all of the file")
    ap.add_argument("--tests-of", default="", metavar="COMMIT",
                    help="run the tests this commit added or changed first, not those of the diff with the base")
    args = ap.parse_args(argv)
    try:
        part = parse_part(args.part)
        max_mutants = args.max_mutants if args.max_mutants is not None else _int_env("PREPUSH_MUTANT_MAX", DEFAULT_MAX_MUTANTS)
        max_seconds = args.max_seconds if args.max_seconds is not None else _int_env("PREPUSH_MUTANT_SECONDS", DEFAULT_MAX_SECONDS)
        with stoppable():
            only = (args.guard_path, args.guard_text) if args.guard_path else None
            return check(Path(args.repo).resolve(), args.base, read_body(args), max_mutants, max_seconds, part=part,
                         only=only, first=args.tests_of)
    except ToolError as err:
        print(f"guard-mutation: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
