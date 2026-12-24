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


# ssh is already strict: a second ssh command could offer the user's own keys.
SSH_PROGRAMS = {"ssh", "/usr/bin/ssh", "/bin/ssh", "/usr/local/bin/ssh", "ssh-keyscan", "/usr/bin/ssh-keyscan"}
SSH_ENV_NAMES = {"GIT_SSH_COMMAND", "GIT_SSH"}


def ssh_builders(source: str, rel: str) -> list[str]:
    """Every place in `source` that can build an ssh command: an argv or a command line that starts with ssh, the env
    variables (as a string or a keyword name) and the git setting that name one, and the runner's program path, read
    from `gitsafe` or imported from it.

    Known limits, not seen: a program name held in a variable or returned by `which`, `env ssh`, a command line with
    anything before `ssh` (`exec`, a space, another folder), a name put together from parts, and `SSH` read through a
    module alias (`import gitsafe as g`, then `g.SSH`) or a star import."""
    if rel == RUNNER:
        return []
    bad = []
    for n in ast.walk(ast.parse(source)):
        hit = False
        if isinstance(n, (ast.List, ast.Tuple)) and n.elts and isinstance(n.elts[0], ast.Constant):
            hit = n.elts[0].value in SSH_PROGRAMS
        elif isinstance(n, ast.Constant) and isinstance(n.value, str):  # an f-string's text parts are constants too
            text = n.value
            hit = (text in SSH_ENV_NAMES or text.lower() == "core.sshcommand"
                   or text.lower().startswith("core.sshcommand=")
                   or any(text.startswith(f"{p} ") for p in SSH_PROGRAMS))
        elif isinstance(n, ast.Attribute):
            hit = n.attr == "SSH" and ast.unparse(n.value).endswith("gitsafe")
        elif isinstance(n, ast.keyword):
            hit = n.arg in SSH_ENV_NAMES
        elif isinstance(n, ast.ImportFrom):
            hit = (n.module or "").endswith("gitsafe") and any(a.name == "SSH" for a in n.names)
        if hit:
            bad.append(f"{rel}:{n.lineno}")
    return bad


@pytest.mark.parametrize("source", [
    'cmd = ["ssh", "-i", key]',
    'cmd = ("/usr/bin/ssh", "-F", "/dev/null")',
    'env["GIT_SSH_COMMAND"] = x',
    'env = {"GIT_SSH": x}',
    'c = f"ssh -i {key} -o IdentitiesOnly=yes"',
    'c = "ssh -i " + key',
    'argv = ["-c", f"core.sshCommand={x}"]',
    'argv = [gitsafe.SSH, "-F", "/dev/null"]',
    'env.update(GIT_SSH_COMMAND=f"{SSH} -i {key}")',
    'env = dict(GIT_SSH_COMMAND=x)',
    'env = dict(os.environ, GIT_SSH=x)',
    'from moshpit.gitsafe import SSH\nargv = [SSH, "-F", "/dev/null"]',
    'from .gitsafe import SSH as S',
    'argv = ["config", "core.sshCommand", x]',
    'argv = ["config", "core.SSHCommand", x]',
])
def test_each_way_to_build_an_ssh_command_is_seen(source):
    assert ssh_builders(source, "x.py")


@pytest.mark.parametrize("source", ['p = ["-c", "protocol.ssh.allow=always"]', 'x = "ssh"', 'm = "the ssh client"'])
def test_other_mentions_of_ssh_are_not_a_second_builder(source):
    assert not ssh_builders(source, "x.py")


def test_only_the_runner_builds_an_ssh_command():
    bad = []
    for p in sorted(SRC.rglob("*.py")):
        bad += ssh_builders(p.read_text(), str(p.relative_to(SRC)))
    # One more place names the variable, only to switch ssh off (`privacy.git_env`).
    off = '{"GIT_SSH_COMMAND": "/bin/false"}'
    assert (SRC / "privacy.py").read_text().count(off) == 1
    bad.remove(next(b for b in bad if b.startswith("privacy.py:")))
    assert not bad, "an ssh command built outside gitsafe.py:\n" + "\n".join(bad)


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
