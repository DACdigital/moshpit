"""Fail-to-pass check: the tests a PR adds or changes must fail on the old source and pass on the new.

Run: scripts/fail-to-pass.sh [--base origin/main] [--head HEAD] [--pr N | --pr-body-file FILE] [--summary FILE]

1. Find the merge base of --base and --head.
2. No change under src/: print "exempt" and stop (docs, config, test-only and UI-only PRs: ui/ is not under src/).
3. Find the test functions added or changed under tests/ (compared as syntax trees, so comments and spacing do not count).
   Detection looks only at the test function's own code. It does not see a changed fixture, conftest.py, helper
   module, module-level parametrize list, or a test in a class not named Test*. A PR that fixes a bug only through
   such a change shows "nothing to check". The report says so.
4. Run them on the base source (src/ from the merge base, everything else from head) and on the head.
   A test should fail on base. One that passes on base does not pin the change.
5. A test that passes on base is accepted only with a line in the PR body:
       fail-to-pass exempt: tests/test_x.py::test_name: reason
   Every exemption is printed in the report with its reason.

The report is markdown. It goes to stdout and is appended to --summary (default $GITHUB_STEP_SUMMARY).
Exit 0: exempt, or every test failed on base (or failed by import) and passes on head. Exit 1: a test passed on
base without an exemption, or a test is skipped on one side only, or a test fails on head. Exit 2: the tool could not run.
A skipped test did not run. Skipped on base and on head: listed as "not run here" with the reason, and the check stays
green. Skipped on one side only: suspect, unless it fails on head. An expected failure (xfail) is not a skip.
A test file that runs longer than 300 s (env FAIL_TO_PASS_FILE_TIMEOUT) is cut off; its tests get "error (hang)".
Granularity: a test function, with all its parametrized cases. A test counts as failed on base if any case failed,
and as skipped only if every case was skipped. If only some cases were skipped, a line in the report says so.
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
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script, `tools` is not importable
from tools import tmpfolder  # noqa: E402

EXEMPT_RE = re.compile(r"^\s*fail-to-pass exempt:\s*(\S+?):\s+(\S.*?)\s*$", re.MULTILINE)
IMPORT_RE = re.compile(r"cannot import name|No module named")
PYTEST = ["-q", "-p", "no:cacheprovider", "--tb=line"]


DEFAULT_FILE_TIMEOUT = 300  # seconds for the pytest run of one test file; a test that waits for a missing feature must not stall the job
HANG = "error (hang)"


def file_timeout() -> int:
    raw = os.environ.get("FAIL_TO_PASS_FILE_TIMEOUT", str(DEFAULT_FILE_TIMEOUT))
    try:
        return int(raw)
    except ValueError:
        raise ToolError(f"FAIL_TO_PASS_FILE_TIMEOUT must be a whole number of seconds, got {raw!r}") from None


LIMITS = ("Detection looks only at the test function's own code. A changed fixture, `conftest.py`, helper module, "
          "module-level parametrize list, or a test in a class not named `Test*` is not detected.")


class ToolError(Exception):
    pass


def git(root: Path, *args: str, raw: bool = False) -> str | bytes:
    p = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    if p.returncode != 0:
        raise ToolError(f"git {args[0]} failed: {p.stderr.decode(errors='replace').strip()[:200]}")
    return p.stdout if raw else p.stdout.decode(errors="replace")


def changed_files(root: Path, base: str, head: str) -> list[str]:
    out = git(root, "diff", "--name-only", "--no-renames", "-z", f"{base}..{head}")
    return [f for f in str(out).split("\0") if f]


def show(root: Path, rev: str, path: str) -> str | None:
    p = subprocess.run(["git", "-C", str(root), "show", f"{rev}:{path}"], capture_output=True)
    return p.stdout.decode(errors="replace") if p.returncode == 0 else None


def test_functions(source: str | None) -> dict[str, str]:
    """qualified name ('Class::test_x' or 'test_x') -> syntax dump, for every test function in the module."""
    if source is None:
        return {}
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    found: dict[str, str] = {}

    def walk(body, prefix):
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                found[prefix + node.name] = ast.dump(node)
            elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                walk(node.body, f"{prefix}{node.name}::")

    walk(tree.body, "")
    return found


def changed_tests(root: Path, mb: str, head: str, files: list[str]) -> list[str]:
    """Node ids (file::name, all parametrized cases) of test functions added or changed between mb and head."""
    ids = []
    for f in files:
        if not (f.startswith("tests/") and Path(f).name.startswith("test_") and f.endswith(".py")):
            continue
        new, old = test_functions(show(root, head, f)), test_functions(show(root, mb, f))
        ids += [f"{f}::{name}" for name, dump in new.items() if old.get(name) != dump]
    return ids


def exemptions(body: str) -> dict[str, str]:
    return {m.group(1): m.group(2) for m in EXEMPT_RE.finditer(body)}


def case_to_id(classname: str, name: str) -> str:
    """junit (classname 'tests.test_x.TestC', name 'test_y[p]') -> 'tests/test_x.py::TestC::test_y'."""
    parts = classname.split(".")
    mod = [p for p in parts if not p.startswith("Test")]
    cls = parts[len(mod):]
    return "/".join(mod) + ".py::" + "::".join(cls + [name.split("[")[0]])


def run_pytest(cwd: Path, ids: list[str], pythonpath: Path | None, temp: Path) -> dict[str, tuple[str, str]]:
    """One pytest run per test file, so a file that does not import cannot stop the others."""
    out: dict[str, tuple[str, str]] = {}
    for f in dict.fromkeys(i.split("::")[0] for i in ids):
        out.update(run_pytest_file(cwd, [i for i in ids if i.split("::")[0] == f], pythonpath, temp))
    return out


def run_pytest_file(cwd: Path, ids: list[str], pythonpath: Path | None, temp: Path) -> dict[str, tuple[str, str]]:
    """Run the node ids of one file. Returns id -> (outcome, detail); outcome is passed, failed, skipped, import, error or "error (hang)"."""
    timeout = file_timeout()
    env = dict(os.environ)
    if pythonpath is not None:
        env["PYTHONPATH"] = str(pythonpath) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"  # no __pycache__ in the checked repository
    with tempfile.TemporaryDirectory(prefix="x", dir=temp) as tmp:
        xml = Path(tmp) / "result.xml"
        # Own process group: on timeout the whole group is killed, so a child of a test does not outlive the run.
        proc = subprocess.Popen([sys.executable, "-m", "pytest", *PYTEST, f"--basetemp={tmp}/pt",
                                 f"--junitxml={xml}", *ids],
                                cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True)
        try:
            proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            return {i: (HANG, f"no result after {timeout} s") for i in ids}
        finally:  # still running: the time ran out, or the tool is being stopped
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.communicate()
        if not xml.exists():
            raise ToolError("pytest wrote no result file")
        return parse_result(xml, ids)


def first_line(text: str) -> str:
    return text.strip().splitlines()[0][:160] if text.strip() else ""


def skip_reason(skip: ET.Element, whole_module: bool) -> str:
    # for a module that skips as a whole, the reason is only in the text: "('path', line, 'Skipped: reason')"
    reason = ast.literal_eval(skip.text or "")[2] if whole_module else skip.get("message") or ""
    return first_line(reason.removeprefix("Skipped: "))


def parse_result(xml: Path, ids: list[str]) -> dict[str, tuple[str, ...]]:
    """id -> (outcome, detail), and the reason of a skipped case as a third item if other cases of the test ran."""
    out: dict[str, tuple[str, ...]] = {}
    case_skips: dict[str, str] = {}
    whole_files: dict[str, tuple[str, str]] = {}  # modules that did not collect, or skipped as a whole
    for case in ET.parse(xml).getroot().iter("testcase"):
        bad = case.find("failure")
        if bad is None:
            bad = case.find("error")
        skip = case.find("skipped")
        if skip is not None and skip.get("type") == "pytest.xfail":
            skip = None  # an expected failure did run
        classname, name = case.get("classname", ""), case.get("name", "")
        # pytest reports a module with no class name
        module = name if name.endswith(".py") else name.replace(".", "/") + ".py"
        if bad is None:
            if skip is not None and not classname:
                whole_files[module] = ("skipped", skip_reason(skip, True))
                continue
            nid = case_to_id(classname, name)
            if skip is not None:
                case_skips[nid] = skip_reason(skip, False)
                out.setdefault(nid, ("skipped", skip_reason(skip, False)))
            elif out.get(nid, ("skipped", ""))[0] == "skipped":  # a case that ran counts over a skipped one
                out[nid] = ("passed", "")
            continue
        text = (bad.get("message") or "") + (bad.text or "")
        if not classname:
            whole_files[module] = ("import" if IMPORT_RE.search(text) else "error", first_line(text))
            continue
        out[case_to_id(classname, name)] = ("failed", first_line(text))
    for i in ids:
        f = i.split("::")[0]
        if f in whole_files:
            out[i] = whole_files[f]
        elif i not in out:
            out[i] = ("error", "no result (not collected)")
        if i in case_skips and out[i][0] != "skipped":
            out[i] = (*out[i], case_skips[i])
    return out


def prepare_base_tree(root: Path, mb: str, head: str, dest: Path) -> None:
    """head tree with src/ replaced by src/ of the merge base; build output the tests rely on is linked in."""
    for rev, paths, target in ((head, None, dest), (mb, ["src"], dest)):
        if paths is None:
            data = git(root, "archive", rev, raw=True)
        else:
            shutil.rmtree(dest / "src", ignore_errors=True)
            data = git(root, "archive", rev, *paths, raw=True)
        p = subprocess.run(["tar", "-x", "-C", str(target)], input=data, capture_output=True)
        if p.returncode != 0:
            raise ToolError("could not unpack the git archive")
    dist = root / "ui" / "dist"
    if dist.is_dir() and not (dest / "ui" / "dist").exists():
        (dest / "ui").mkdir(exist_ok=True)
        (dest / "ui" / "dist").symlink_to(dist)


def build_report(mb: str, rows: list[dict], exempt: dict[str, str], note: str = "") -> tuple[str, int]:
    lines = ["## Fail-to-pass", ""]
    if note:
        lines += [note]
        return "\n".join(lines) + "\n", 0
    lines += [f"Merge base: `{mb[:10]}`. Tests added or changed by this PR, run on the source of the merge base and on the PR head.", ""]
    lines += ["| Test | On base | On head |", "|---|---|---|"]
    for r in rows:
        base = {"failed": "failed (good)", "passed": "PASSED (suspect)", "import": "fails by import (look)",
                "error": "error (not a test failure)", "skipped": "skipped", HANG: HANG}[r["base"][0]]
        if r["id"] in exempt:
            base += " - exempt"
        lines.append(f"| `{r['id']}` | {base} | {r['head'][0]} |")
    bad = [r for r in rows if r["head"][0] not in ("passed", "skipped")]
    not_run = [r for r in rows if r["base"][0] == r["head"][0] == "skipped"]
    one_sided = [r for r in rows if r not in bad and (r["base"][0] == "skipped") != (r["head"][0] == "skipped")]
    suspect = [r for r in rows if (r in one_sided or r["base"][0] in ("passed", "error", HANG))
               and r["id"] not in exempt]
    imports = [r for r in rows if r["base"][0] == "import" and r not in one_sided and r["id"] not in exempt]
    used = [r for r in rows if r["id"] in exempt]
    lines.append("")
    for r in used:
        lines.append(f"- Exempt: `{r['id']}`: {exempt[r['id']]}")
    unused = [i for i in exempt if i not in {r["id"] for r in rows}]
    for i in unused:
        lines.append(f"- Exemption not used (no such changed test): `{i}`: {exempt[i]}")
    for r in not_run:
        lines.append(f"- Not run here: `{r['id']}`: {r['head'][1]} (check that it ran in the tests job)")
    for r in rows:
        reasons = [r[side][2] for side in ("head", "base") if len(r[side]) > 2]
        if reasons:
            lines.append(f"- Some cases not run here: `{r['id']}`: {reasons[0]} (check that they ran in the tests job)")
    for r in imports:
        lines.append(f"- Fails by import on base: `{r['id']}` ({r['base'][1]}). The test needs a name that is new in this PR. A reviewer must look.")
    for r in suspect:
        if r in one_sided:
            side = "base" if r["base"][0] == "skipped" else "head"
            why = f"skipped on {side} only ({r[side][1]})"
        elif r["base"][0] == "passed":
            why = "passes on base: it does not pin the change"
        else:
            why = f"base run broke ({r['base'][0]}): {r['base'][1]}"
        lines.append(f"- **Suspect:** `{r['id']}` {why}. Fix the test, or add a PR body line `fail-to-pass exempt: {r['id']}: <reason>`.")
    for r in bad:
        lines.append(f"- **Fails on head:** `{r['id']}` {r['head'][1]}")
    failed = sum(r["base"][0] == "failed" for r in rows)
    lines += ["", f"Result: {len(rows)} tests; {failed} failed on base; {len(suspect)} suspect; {len(imports)} fail by import; "
                  f"{len(used)} exempt; {len(bad)} fail on head; "
                  f"{len(not_run)} not run here.", "", LIMITS]
    return "\n".join(lines) + "\n", 1 if (suspect or bad) else 0


def check(root: Path, base: str, head: str, body: str) -> tuple[str, int]:
    mb = str(git(root, "merge-base", base, head)).strip()
    files = changed_files(root, mb, head)
    if not any(f.startswith("src/") for f in files):
        return build_report(mb, [], {}, "Result: exempt. No change under `src/` (docs, config, test-only and UI-only PRs), "
                                         "so there is nothing for a test to pin.")
    ids = changed_tests(root, mb, head, files)
    if not ids:
        return build_report(mb, [], {}, "Result: nothing to check. `src/` changed but no test was added or changed. "
                                         "The reviewer decides whether that is acceptable.\n\n" + LIMITS)
    exempt = exemptions(body)
    with tmpfolder.folder() as temp:
        scratch = temp / "g"
        scratch.mkdir()
        prepare_base_tree(root, mb, head, scratch)
        on_base = run_pytest(scratch, ids, scratch / "src", temp)
        on_head = run_pytest(root, ids, root / "src", temp)
    rows = [{"id": i, "base": on_base[i], "head": on_head[i]} for i in ids]
    return build_report(mb, rows, exempt)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--base", default="origin/main")
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--pr", help="pull request number; its body is read with gh pr view")
    ap.add_argument("--pr-body-file", help="read the pull request body from this file")
    ap.add_argument("--summary", default=os.environ.get("GITHUB_STEP_SUMMARY"), help="append the report here")
    ap.add_argument("--repo", default=".", help="the repository to check")
    a = ap.parse_args(argv)
    with _signals_exit():
        return run(a)


@contextmanager
def _signals_exit() -> Iterator[None]:
    """TERM or HUP becomes SystemExit, so the test run is killed and the temp folder deleted on the way out."""
    signals = (signal.SIGTERM, signal.SIGHUP)

    def stop(signum: int, _frame: object) -> None:
        for other in signals:
            signal.signal(other, signal.SIG_IGN)  # a second signal must not cut the cleanup short
        raise SystemExit(128 + signum)

    previous = {s: signal.getsignal(s) for s in signals}
    for signum, handler in previous.items():
        if handler != signal.SIG_IGN:
            signal.signal(signum, stop)
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def run(a: argparse.Namespace) -> int:
    body = ""
    try:
        if a.pr_body_file:
            body = Path(a.pr_body_file).read_text(encoding="utf-8", errors="replace")
        elif a.pr:
            p = subprocess.run(["gh", "pr", "view", a.pr, "--json", "body", "-q", ".body"], capture_output=True, text=True)
            if p.returncode != 0:
                raise ToolError("gh pr view failed; no exemptions can be read")
            body = p.stdout
        report, code = check(Path(a.repo).resolve(), a.base, a.head, body)
    except ToolError as e:
        print(f"fail-to-pass: {e}", file=sys.stderr)
        return 2
    print(report)
    if a.summary:
        with open(a.summary, "a", encoding="utf-8") as fh:
            fh.write(report)
    return code


if __name__ == "__main__":
    sys.exit(main())
