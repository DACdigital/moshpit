"""A static check of the forge path: no module of src/moshpit/integrations reads the process environment, and none
starts a process with an env it did not name.

It parses the modules with `ast` (a text search is bypassed by `from os import environ`, `import os as o; o.environ`,
`getattr(os, "environ")` or `vars(os)`). `config.py` needs no exception: it reads no environment. `push.py` runs
`git push` over ssh, which needs the machine PATH and HOME: it is scanned for every environment name, and it is the
only module that may call `forge_free_env` (it never runs gh or glab).

Three more rules close the other ways to hand the process env to a child:
- every call that starts a process (subprocess, os.system and os.exec*, os.spawn*, asyncio.create_subprocess_*) names
  its `env=` and it is not None; a start function that is only referenced (functools.partial) or fetched with a built
  name (`getattr`) is refused;
- `git_env`, `minimal_env` and `project_env` read os.environ: they may appear only in push.py and review_post.py, and
  only as the `env=` of a `git` call.
"""

import ast
from pathlib import Path

import pytest

from moshpit import integrations

ENV_NAMES = {"environ", "environb", "getenv", "getenvb", "putenv", "unsetenv"}
MAY_CALL_FORGE_FREE_ENV = {"push.py"}
MAY_USE_PROCESS_ENV_FOR_GIT = {"push.py", "review_post.py"}
PROCESS_ENV_HELPERS = {"git_env", "minimal_env", "project_env"}
START_MODULES = {"subprocess", "os", "asyncio", "pty"}
START_FUNCS = {
    "subprocess": {"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput"},
    "os": {"system", "popen", "execl", "execle", "execlp", "execlpe", "execv", "execve", "execvp", "execvpe", "spawnl",
           "spawnle", "spawnlp", "spawnlpe", "spawnv", "spawnve", "spawnvp", "spawnvpe", "posix_spawn", "posix_spawnp",
           "startfile"},
    "asyncio": {"create_subprocess_exec", "create_subprocess_shell"},
    "pty": {"spawn"},
}
NO_ENV_KEYWORD = {("os", n) for n in START_FUNCS["os"]} | {("pty", "spawn")}  # these take no named env at all
ALL_START_NAMES = set().union(*START_FUNCS.values())
DYNAMIC_IMPORTS = {"__import__", "import_module"}


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    return {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def _module_aliases(tree: ast.AST) -> dict[str, str]:
    """name in the file -> the start module it stands for (`import subprocess as sp` gives sp -> subprocess)."""
    out: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name in START_MODULES:
                    out[a.asname or a.name] = a.name
    return out


def _env_named(call: ast.Call) -> bool:
    for kw in call.keywords:
        if kw.arg == "env":
            return not (isinstance(kw.value, ast.Constant) and kw.value.value is None)
    return False  # no env=, or only **kwargs: not a literal env


def _is_git_call(call: ast.AST | None) -> bool:
    return (isinstance(call, ast.Call) and bool(call.args) and isinstance(call.args[0], ast.List)
            and bool(call.args[0].elts) and isinstance(call.args[0].elts[0], ast.Constant)
            and call.args[0].elts[0].value == "git")


def violations(source: str, name: str = "forge.py") -> list[str]:  # TEMP: the scan as it was before this round
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        names: list[str] = []
        if isinstance(node, ast.Name):
            names = [node.id]
        elif isinstance(node, ast.Attribute):
            names = [node.attr]
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name.split(".")[-1] for a in node.names] + [a.name for a in node.names]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            names = [node.value]
        for n in names:
            if n in ENV_NAMES or n in {"vars", "__dict__"}:
                found.append(f"line {getattr(node, 'lineno', '?')}: {n}")
            elif n == "forge_free_env" and name not in MAY_CALL_FORGE_FREE_ENV:
                found.append(f"line {getattr(node, 'lineno', '?')}: {n}")
    return found


def new_violations(source: str, name: str = "forge.py") -> list[str]:
    """What `source`, as the module `name`, does that the forge path must not. Empty when it is clean."""
    tree = ast.parse(source)
    parents = _parents(tree)
    aliases = _module_aliases(tree)
    may_forge_free = name in MAY_CALL_FORGE_FREE_ENV
    may_process_env = name in MAY_USE_PROCESS_ENV_FOR_GIT
    found: list[str] = []

    def add(node: ast.AST, what: str) -> None:
        found.append(f"line {getattr(node, 'lineno', '?')}: {what}")

    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Name):
            names = [node.id]
        elif isinstance(node, ast.Attribute):
            names = [node.attr]
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name.split(".")[-1] for a in node.names] + [a.name for a in node.names]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            names = [node.value]  # getattr(os, "environ")
        for n in names:
            if n in ENV_NAMES or n in {"vars", "__dict__"} or n in DYNAMIC_IMPORTS:
                add(node, n)
            elif n == "forge_free_env" and not may_forge_free:
                add(node, n)
            elif n in PROCESS_ENV_HELPERS:
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    if not may_process_env:
                        add(node, n)
                else:
                    kw = parents.get(node)
                    call = parents.get(kw) if kw is not None else None
                    while isinstance(kw, ast.IfExp):  # env=git_env() if env is None else env
                        kw = parents.get(kw)
                    ok = False
                    if isinstance(kw, ast.keyword) and kw.arg == "env":
                        call = parents.get(kw)
                        ok = may_process_env and _is_git_call(call)
                    if not ok:
                        add(node, f"{n} outside the env of a git call")

        if isinstance(node, ast.ImportFrom) and node.module in START_MODULES:
            for a in node.names:
                if a.name == "*" or a.name in START_FUNCS[node.module]:
                    add(node, f"from {node.module} import {a.name}")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr":
            second = node.args[1] if len(node.args) > 1 else None
            if not (isinstance(second, ast.Constant) and isinstance(second.value, str)):
                add(node, "getattr with a built name")
            elif second.value in ALL_START_NAMES:
                add(node, f"getattr {second.value}")
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in aliases:
            mod = aliases[node.value.id]
            if node.attr not in START_FUNCS[mod]:
                continue
            parent = parents.get(node)
            if not (isinstance(parent, ast.Call) and parent.func is node):
                add(node, f"{mod}.{node.attr} is not called here")
            elif (mod, node.attr) in NO_ENV_KEYWORD:
                add(node, f"{mod}.{node.attr} cannot name its env")
            elif not _env_named(parent):
                add(node, f"{mod}.{node.attr} without an env=")
    return found


BYPASSES = {
    "attribute": "import os\nx = os.environ['A']\n",
    "from import": "from os import environ\n",
    "from import alias": "from os import environ as e\n",
    "module alias": "import os as o\nx = o.environ\n",
    "getenv": "import os\nx = os.getenv('A')\n",
    "environb": "import os\nx = os.environb\n",
    "putenv": "import os\nos.putenv('A', 'b')\n",
    "getattr string": "import os\nx = getattr(os, 'environ')\n",
    "getattr built string": "import os\nx = getattr(os, 'env' + 'iron')\n",
    "getattr built string in a variable": "import os\nn = ''.join(['env', 'iron'])\nx = getattr(os, n)\n",
    "vars": "import os\nx = vars(os)['environ']\n",
    "dict": "import os\nx = os.__dict__\n",
    "dynamic import": "m = __import__('os')\n",
    "import_module": "import importlib\nm = importlib.import_module('os')\n",
    "forge_free_env": "from moshpit import privacy\nx = privacy.forge_free_env()\n",
    "forge_free_env import": "from moshpit.privacy import forge_free_env\n",
    # a child that inherits the process env: no env, or env=None
    "subprocess.run no env": "import subprocess\nsubprocess.run(['gh', 'x'])\n",
    "subprocess.run env None": "import subprocess\nsubprocess.run(['gh', 'x'], env=None)\n",
    "subprocess.run kwargs": "import subprocess\nsubprocess.run(['gh', 'x'], **opts)\n",
    "subprocess.Popen no env": "import subprocess\nsubprocess.Popen(['gh', 'x'])\n",
    "subprocess.call no env": "import subprocess\nsubprocess.call(['gh', 'x'])\n",
    "subprocess.check_call no env": "import subprocess\nsubprocess.check_call(['gh', 'x'])\n",
    "subprocess.check_output no env": "import subprocess\nsubprocess.check_output(['gh', 'x'])\n",
    "subprocess.getoutput": "import subprocess\nsubprocess.getoutput('gh x')\n",
    "subprocess alias no env": "import subprocess as sp\nsp.run(['gh', 'x'])\n",
    "os.system": "import os\nos.system('gh x')\n",
    "os.popen": "import os\nos.popen('gh x')\n",
    "os.execvp": "import os\nos.execvp('gh', ['gh'])\n",
    "os.execve with an env": "import os\nos.execve('/bin/gh', ['gh'], {})\n",
    "os.spawnl": "import os\nos.spawnl(os.P_WAIT, '/bin/gh', 'gh')\n",
    "os.posix_spawn": "import os\nos.posix_spawn('/bin/gh', ['gh'], {})\n",
    "asyncio exec no env": "import asyncio\nasyncio.create_subprocess_exec('gh', 'x')\n",
    "asyncio shell env None": "import asyncio\nasyncio.create_subprocess_shell('gh x', env=None)\n",
    "from subprocess import run": "from subprocess import run\n",
    "from subprocess import star": "from subprocess import *\n",
    "from os import system": "from os import system\n",
    "from asyncio import exec": "from asyncio import create_subprocess_exec\n",
    "partial of subprocess.run": "import functools, subprocess\nrun = functools.partial(subprocess.run, ['gh', 'x'])\n",
    "subprocess.run passed along": "import subprocess\nf = subprocess.run\n",
    "getattr subprocess run": "import subprocess\nf = getattr(subprocess, 'run')\n",
    "getattr subprocess built": "import subprocess\nf = getattr(subprocess, 'ru' + 'n')\n",
    # the helpers that copy the process env
    "default_runner env None": "from moshpit.integrations import forge\nforge.default_runner(['gh'], env=None)\n",
    "git_env in the forge module": "from moshpit.privacy import git_env\n",
    "git_env passed to the runner": ("from moshpit import privacy\nrunner(['gh', 'x'], env=privacy.git_env())\n"),
    "minimal_env passed to the runner": "from moshpit import privacy\nrunner(['gh', 'x'], env=privacy.minimal_env())\n",
    "project_env passed to the runner": "from moshpit import privacy\nrunner(['gh', 'x'], env=privacy.project_env())\n",
    "git_env into a variable": "from moshpit import privacy\nenv = privacy.git_env()\n",
    "git_env for a tool that is not git": ("import subprocess\nfrom moshpit.privacy import git_env\n"
                                          "subprocess.run(['gh', 'x'], env=git_env())\n"),
}
BYPASS_MODULE = {  # modules that may use the process env for git: the bypass is that the call is not git
    "git_env for a tool that is not git": "review_post.py",
    "git_env into a variable": "push.py",
}


@pytest.mark.parametrize("name", BYPASSES)
def test_the_scan_catches_every_way_to_reach_the_environment(name):
    assert violations(BYPASSES[name], BYPASS_MODULE.get(name, "forge.py")), name


def test_the_scan_lets_plain_code_and_prose_pass():
    assert violations('"""The environment is not read here."""\nimport os\nx = os.path.join("a", "b")\n') == []


@pytest.mark.parametrize("source", [
    "import subprocess\nsubprocess.run(['gh', 'x'], env=env)\n",
    "import subprocess\nsubprocess.run(['gh', 'x'], env=tool_env())\n",
    "import subprocess as sp\nsp.run(['gh', 'x'], env={'A': 'b'})\n",
    "import asyncio\nasyncio.create_subprocess_exec('gh', 'x', env=env)\n",
    "class C:\n    def go(self):\n        self.run(['gh'], env=e)\n        runner.run(['gh'])\n",  # an injected runner
])
def test_a_call_that_names_its_env_passes(source):
    assert violations(source) == []


def test_git_env_is_allowed_for_a_git_call_in_push_and_review_post_only():
    src = ("import subprocess\nfrom moshpit.privacy import git_env\n"
           "subprocess.run(['git', '-C', 'r', 'status'], env=git_env() if env is None else env)\n")
    assert violations(src, "push.py") == [] and violations(src, "review_post.py") == []
    for other in ("forge.py", "gitlab.py", "config.py", "plane.py"):
        assert violations(src, other), other


def test_the_forge_path_reads_no_process_env():
    root = Path(integrations.__file__).parent
    files = sorted(root.glob("*.py"))
    assert {"forge.py", "gitlab.py", "push.py", "review_post.py"} <= {f.name for f in files}
    bad = {f.name: v for f in files if (v := violations(f.read_text(), f.name))}
    assert not bad, bad
