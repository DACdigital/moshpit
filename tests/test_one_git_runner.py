"""Only src/moshpit/gitsafe.py builds a git or ssh argv. Structural: the AST of every other file is searched for a
list or tuple whose first word is git or ssh (however the call around it is spelled), and for the names that carry a
git or ssh command in an env. Until the sweep of the other call sites (the last part of the mirror work) is done the
real source tree only WARNS, with the list of files; flip STRICT then. The detector itself is tested hard."""

import ast
import warnings
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "moshpit"
RUNNER = "gitsafe.py"
STRICT = False  # becomes True when every call site is on the runner
PROGRAMS = {"git", "ssh", "/usr/bin/git", "/usr/bin/ssh", "/bin/git", "/usr/local/bin/git"}
ENV_NAMES = {"GIT_SSH_COMMAND", "GIT_SSH", "GIT_PROXY_COMMAND", "GIT_EXEC_PATH", "GIT_ASKPASS"}


def violations(source: str, rel: str) -> list[str]:
    """Every place in `source` (the file `rel` under src/moshpit) that builds a git or ssh argv or names a git env
    variable that runs a program."""
    if rel == RUNNER:
        return []
    bad = []
    for n in ast.walk(ast.parse(source)):
        if isinstance(n, (ast.List, ast.Tuple)) and n.elts:
            first = n.elts[0]
            if isinstance(first, ast.Constant) and first.value in PROGRAMS:
                bad.append(f"{rel}:{n.lineno} argv starting with {first.value!r}")
            elif isinstance(first, ast.Starred):
                pass
        elif isinstance(n, ast.Call):
            f = ast.unparse(n.func)
            if f.endswith(("shutil.which", "which")) and n.args and isinstance(n.args[0], ast.Constant) \
                    and n.args[0].value in {"git", "ssh"}:
                bad.append(f"{rel}:{n.lineno} which({n.args[0].value!r})")
        elif isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value in ENV_NAMES:
            bad.append(f"{rel}:{n.lineno} {n.value}")
    return bad


@pytest.mark.parametrize("source", [
    'import subprocess\nsubprocess.run(["git", "status"])',
    'x = ("git", "-C", p)',
    'cmd = ["/usr/bin/ssh", "-F", "/dev/null"]',
    'argv = ["git"] + rest',
    'import shutil\nexe = shutil.which("git")',
    'env["GIT_SSH_COMMAND"] = "x"',
    'f(env={"GIT_ASKPASS": "x"})',
])
def test_the_detector_sees_each_known_way_to_start_git_or_ssh(source):
    assert violations(source, "x.py")


@pytest.mark.parametrize("source", [
    'a = ["gitsafe", "x"]', 'a = ["status", "git"]', 'x = "git"', 'subprocess.run(argv)',
])
def test_the_detector_is_quiet_on_other_code(source):
    assert not violations(source, "x.py")


def test_the_runner_itself_is_exempt():
    assert violations('a = ["git", "x"]', "gitsafe.py") == []


def test_every_file_in_src_is_listed_as_clean_or_warned():
    bad = []
    for p in sorted(SRC.rglob("*.py")):
        bad += violations(p.read_text(), str(p.relative_to(SRC)))
    if not bad:
        return
    if STRICT:
        pytest.fail("git or ssh built outside gitsafe.py:\n" + "\n".join(bad))
    warnings.warn("git or ssh argv built outside gitsafe.py (warning only until the sweep is done):\n"
                  + "\n".join(bad), stacklevel=1)
