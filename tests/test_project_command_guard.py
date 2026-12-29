"""Project code starts in one place only: moshpit.sandbox.run_project_command. This guard reads every src file.

It resolves import aliases (`import subprocess as sp`, `from subprocess import Popen as P`, `run = subprocess.run`) and
looks at every use of a process-starting callable, a call or a reference. A new way to start a process outside the
runner fails here; `test_the_guard_*` feed it one snippet per way to prove that it sees each."""

import ast
import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "moshpit"
RUNNER = "sandbox.py"
SUBPROCESS_CALLS = {"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput"}
ASYNC_CALLS = {"create_subprocess_exec", "create_subprocess_shell"}
# Files whose subprocess calls start only a fixed tool of moshpit's own (git, a forge CLI, the agent CLI), never a
# project command. A call in them must name its program as a string literal, or be listed in FIXED_TOOL_CALLS.
FIXED_TOOL_FILES = {
    "flow/hygiene.py", "flow/codemap.py", "template.py", "flow/gitio.py", "gitsafe.py",
    "integrations/push.py", "integrations/review_post.py", "gates/autonomy.py", "gates/approvals.py",
}
FIXED_TOOL_CALLS = {  # (file, the one enclosing function): why it is not a project command
    ("integrations/forge.py", "default_runner"): "argv built by forge.py for gh or glab",
    ("workers/claude.py", "check"): "the agent CLI's own `auth status`",
    ("folder_dialog.py", "_popen"): "the desktop folder dialog (gdbus, zenity, kdialog) with a fixed argv",
    ("upload_pack_wrapper.py", "main"): "the sandbox command of the mirror import, built by gitsafe.fetch_import",
}
FIXED_PROGRAMS = {"git"}
# The runner's own low-level starters: only the mobile check and render drivers may use one (the render driver runs
# inside the sandbox, the mobile check driver starts two).
RUNNER_INTERNALS = {"moshpit.sandbox.run_beside", "moshpit.sandbox.start_beside", "moshpit.sandbox.spawn_group", "moshpit.sandbox._run_group", "moshpit.sandbox.run_host_group",
                    # git with the caller's own options and env, and no allow list: as free as the starters above
                    "moshpit.gitsafe.run_as_person"}
RUNNER_INTERNAL_ALLOWED = {("flow/mobilecheck.py", "run_project", "moshpit.sandbox.run_beside"),
                           ("flow/mobilecheck.py", "drive", "moshpit.sandbox.spawn_group"),
                           ("flow/mobilecheck.py", "drive", "moshpit.sandbox.run_host_group"),
                           ("flow/render_driver.py", "drive", "moshpit.sandbox.spawn_group"),
                           # the builder's browser: its caller gives it the accepted start command
                           ("flow/browser.py", "start", "moshpit.sandbox.start_beside"),
                           # the fetch of an existing project, with the person's own access
                           ("flow/attach_fetch.py", "_run", "moshpit.gitsafe.run_as_person"),
                           ("gitsafe.py", "_spawn", "moshpit.sandbox.run_host_group"),
                           # the agent CLI's own `--version` and `auth status`, on the host as the run itself starts it
                           ("workers/claude.py", "cli_version_line", "moshpit.sandbox.run_host_group"),
                           # not the host: it runs inside the sandbox of a setup command, which takes its place
                           ("setup_guard.py", "main", "os.execvp")}
OS_START = re.compile(r"(system|popen|exec\w*|spawn\w*|posix_spawn\w*|fork\w*)$")
DYNAMIC = {"__import__", "importlib.import_module"}
DANGEROUS_MODULES = {"subprocess", "os", "pty", "multiprocessing", "asyncio", "posix", "nt", "_posixsubprocess", "ctypes",
                     "concurrent.futures", "moshpit.sandbox"}


def _files():
    return sorted(p for p in SRC.rglob("*.py") if p.relative_to(SRC).as_posix() != RUNNER)


def _module_of(rel: str) -> list[str]:
    parts = ["moshpit", *rel[:-3].split("/")]
    return parts[:-1]  # the package of the file


def _aliases(tree, rel: str) -> dict[str, str]:
    """name -> dotted origin, for imports and for `name = <dotted expression>` assignments (resolved in order)."""
    al: dict[str, str] = {}
    pkg = _module_of(rel)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    al[a.asname] = a.name
                else:
                    al[a.name.split(".")[0]] = a.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = pkg[: len(pkg) - (node.level - 1)]
                mod = ".".join([*base, *( [node.module] if node.module else [])])
            else:
                mod = node.module or ""
            for a in node.names:
                al[a.asname or a.name] = f"{mod}.{a.name}"
    for node in ast.walk(tree):  # `run = subprocess.run`, `P = sp.Popen`
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            q = _dotted(node.value, al)
            if q:
                al[node.targets[0].id] = q
    return al


def _dotted(node, al) -> str | None:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    root = al.get(node.id, node.id)
    return ".".join([root, *reversed(parts)])


def _kind(q: str | None, attr: str) -> str | None:
    """What a resolved name starts, or None."""
    if attr in ("subprocess_exec", "subprocess_shell"):
        return "loop-subprocess"
    if not q:
        return None
    mod, _, name = q.rpartition(".")
    if mod == "subprocess" and name in SUBPROCESS_CALLS:
        return "subprocess"
    if mod in ("asyncio", "asyncio.subprocess") and name in ASYNC_CALLS:
        return "asyncio-subprocess"
    if mod in ("os", "posix", "nt") and OS_START.match(name):
        return "os"
    if OS_START.match(name) and mod.split(".")[-1] in ("os", "_os"):  # `shutil.os.system`
        return "os"
    if mod == "anyio" and name in ("run_process", "open_process"):
        return "anyio-process"
    if q == "anyio.to_process" or q.startswith("anyio.to_process."):
        return "anyio-process"
    if q == "pty" or q.startswith("pty."):
        return "pty"
    if q.split(".")[0] == "multiprocessing" or q.startswith("concurrent.futures.ProcessPoolExecutor"):
        return "multiprocessing"
    if q in RUNNER_INTERNALS:
        return q
    if q in DYNAMIC:
        return "dynamic-import"
    return None


def _parents(tree):
    return {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}


def _enclosing(node, parents) -> str:
    while node in parents:
        node = parents[node]
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return node.name
    return ""


def _annotation_nodes(tree) -> set:
    out = set()
    for n in ast.walk(tree):
        anns = []
        if isinstance(n, ast.arg) and n.annotation:
            anns.append(n.annotation)
        elif isinstance(n, ast.AnnAssign):
            anns.append(n.annotation)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.returns:
            anns.append(n.returns)
        for a in anns:
            out.update(ast.walk(a))
    return out


def violations(source: str, rel: str) -> list[str]:
    """Every way `source` (the file `rel` under src/moshpit) starts a process outside the runner."""
    tree = ast.parse(source)
    al, parents, ann = _aliases(tree, rel), _parents(tree), _annotation_nodes(tree)
    local = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
    bad = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "shell" and not (isinstance(kw.value, ast.Constant) and kw.value.value is False):
                    bad.append(f"{rel}:{node.lineno} shell=True")
        if not isinstance(node, (ast.Attribute, ast.Name)) or node in ann:
            continue
        if isinstance(parents.get(node), ast.Attribute):
            continue  # judge the whole chain once, from its outermost node
        if isinstance(node, ast.Name) and node.id in local:
            continue  # a function of this very file that happens to share a name
        if isinstance(node, ast.Name) and isinstance(getattr(node, "ctx", None), ast.Store):
            continue
        q = _dotted(node, al)
        kind = _kind(q, node.attr if isinstance(node, ast.Attribute) else "")
        if kind is None:
            continue
        here = _enclosing(node, parents)
        if (rel, here, q) in RUNNER_INTERNAL_ALLOWED:
            continue
        if kind == "dynamic-import":
            call = parents.get(node)
            arg = call.args[0] if isinstance(call, ast.Call) and call.args else None
            if isinstance(arg, ast.Constant) and arg.value not in DANGEROUS_MODULES:
                continue  # `__import__("re")` and the like: a plain module, not a way to start a process
        if kind in ("subprocess", "asyncio-subprocess"):
            call = parents.get(node)
            first = call.args[0] if isinstance(call, ast.Call) and call.func is node and call.args else None
            literal = isinstance(first, ast.List) and first.elts and (
                (isinstance(first.elts[0], ast.Constant) and first.elts[0].value in FIXED_PROGRAMS)
                or (isinstance(first.elts[0], ast.Starred) and ast.unparse(first.elts[0].value) == "git"))
            listed = (rel, here) in FIXED_TOOL_CALLS
            if listed or (literal and rel in FIXED_TOOL_FILES):
                continue
            bad.append(f"{rel}:{node.lineno} {q}: only a literal git argv in a fixed-tool file, or a listed call")
            continue
        bad.append(f"{rel}:{node.lineno} {q or node.attr}: {kind} starts a process outside the runner")
    return bad


def test_the_runner_module_exists():
    assert (SRC / RUNNER).is_file(), "src/moshpit/sandbox.py holds run_project_command"


def test_no_process_starts_outside_the_runner():
    bad = []
    for p in _files():
        bad += violations(p.read_text(), p.relative_to(SRC).as_posix())
    assert not bad, f"a project command may start only through run_project_command: {bad}"


def test_every_listed_fixed_tool_call_still_exists():
    for rel, fn in FIXED_TOOL_CALLS:
        tree = ast.parse((SRC / rel).read_text())
        funcs = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        assert fn in funcs, f"{rel} has no function {fn}: the exemption names a function that is gone"


# The guard itself: one snippet per way to start a process. Each must be flagged in an ordinary module. ---------------

PATTERNS = {
    "subprocess run": "import subprocess\nsubprocess.run(c, shell=True)\n",
    "alias import": "import subprocess as sp\nsp.run(c)\n",
    "from import": "from subprocess import Popen\nPopen(c)\n",
    "from import as": "from subprocess import Popen as P\nP(c)\n",
    "assigned alias": "import subprocess\nrun = subprocess.check_output\nrun(c)\n",
    "reference passed on": "import subprocess\nmap(subprocess.call, cmds)\n",
    "os.system": "import os\nos.system(c)\n",
    "os.popen": "import os as o\no.popen(c)\n",
    "os.execvpe": "import os\nos.execvpe('sh', ['sh'], {})\n",
    "os.execv": "from os import execv\nexecv('/bin/sh', ['sh'])\n",
    "os.spawnlp": "import os\nos.spawnlp(os.P_WAIT, 'sh', 'sh')\n",
    "os.posix_spawnp": "import os\nos.posix_spawnp('sh', ['sh'], {})\n",
    "os.fork": "import os\nos.fork()\n",
    "pty.spawn": "import pty\npty.spawn(c)\n",
    "pty from": "from pty import fork\nfork()\n",
    "multiprocessing process": "import multiprocessing\nmultiprocessing.Process(target=f).start()\n",
    "multiprocessing context": "import multiprocessing as mp\nmp.get_context('spawn').Process(target=f)\n",
    "process pool": "from concurrent.futures import ProcessPoolExecutor\nProcessPoolExecutor()\n",
    "asyncio exec": "import asyncio\nasync def f():\n    await asyncio.create_subprocess_exec(c)\n",
    "asyncio shell": "import asyncio\nasync def f():\n    await asyncio.create_subprocess_shell(c)\n",
    "asyncio from": "from asyncio import create_subprocess_exec\nasync def f():\n    await create_subprocess_exec(c)\n",
    "loop exec": "async def f(loop):\n    await loop.subprocess_exec(P, c)\n",
    "spawn_group": "from moshpit import sandbox\nsandbox.spawn_group(c, cwd='.', stdout=None)\n",
    "spawn_group from": "from moshpit.sandbox import spawn_group\nspawn_group(c, cwd='.', stdout=None)\n",
    "_run_group": "from moshpit import sandbox as s\ns._run_group(['sh', '-c', c], cwd='.', env=None, timeout=1, max_output=1)\n",
    "run_host_group": "from moshpit import sandbox\nsandbox.run_host_group(c, cwd='.', env={}, timeout=1, max_output=1)\n",
    "run_host_group from": "from moshpit.sandbox import run_host_group\nrun_host_group(c, cwd='.', env={}, timeout=1, max_output=1)\n",
    "run_host_group alias": "from moshpit import sandbox as s\ns.run_host_group(['sh'], cwd='.', env={}, timeout=1, max_output=1)\n",
    "run_as_person": "from moshpit import gitsafe\ngitsafe.run_as_person(['x'], {}, cwd, timeout=1, max_output=1)\n",
    "run_as_person from": "from moshpit.gitsafe import run_as_person\nrun_as_person(['x'], {}, cwd, timeout=1, max_output=1)\n",
    "_run_group relative": "from . import sandbox\nsandbox._run_group(['sh'], cwd='.', env=None, timeout=1, max_output=1)\n",
    "import_module": "import importlib\nimportlib.import_module('subprocess')\n",
    "__import__": "__import__('os').system(c)\n",
    "anyio.run_process": "import anyio\nasync def f():\n    await anyio.run_process(c)\n",
    "anyio.open_process": "import anyio\nasync def f():\n    await anyio.open_process(c)\n",
    "from anyio import run_process": "from anyio import run_process\nasync def f():\n    await run_process(c)\n",
    "from anyio import open_process": "from anyio import open_process\nasync def f():\n    await open_process(c)\n",
    "anyio.to_process.run_sync": "import anyio\nasync def f():\n    await anyio.to_process.run_sync(g)\n",
    "from anyio import to_process": "from anyio import to_process\nasync def f():\n    await to_process.run_sync(g)\n",
    "from anyio.to_process import run_sync": "from anyio.to_process import run_sync\nasync def f():\n    await run_sync(g)\n",
    "import_module os": "import importlib\nimportlib.import_module('os').system(c)\n",
    "import_module posix": "import importlib\nimportlib.import_module('posix').system(c)\n",
    "import_module nt": "import importlib\nimportlib.import_module('nt').system(c)\n",
    "__import__ nt": "__import__('nt').system(c)\n",
    "shutil.os": "import shutil\nshutil.os.system(c)\n",
    "pathlib.os": "import pathlib\npathlib.os.system(c)\n",
    "tempfile._os": "import tempfile\ntempfile._os.system(c)\n",
    "unlisted function in the forge file": "import subprocess\ndef other(argv):\n    return subprocess.run(argv)\n",
    "non-git argv": "import subprocess\nsubprocess.run(['make', 'test'])\n",
    "unlisted function in the agent CLI file": "import asyncio\nasync def other():\n    await asyncio.create_subprocess_exec('x')\n",
}


@pytest.mark.parametrize("name", sorted(PATTERNS))
def test_the_guard_flags(name):
    rel = "integrations/forge.py" if name.endswith("forge file") else (
        "workers/claude.py" if name.startswith("unlisted") else "mod.py")
    assert violations(PATTERNS[name], rel), name


def test_shell_true_is_flagged_even_in_a_fixed_tool_file_with_a_literal_git_argv():
    """The literal git argv is allowed there; shell=True on the same call is not."""
    fine = "import subprocess\ndef g():\n    return subprocess.run(['git', 'status'])\n"
    shell = "import subprocess\ndef g():\n    return subprocess.run(['git', 'status'], shell=True)\n"
    assert violations(fine, "flow/gitio.py") == []
    assert any("shell=True" in b for b in violations(shell, "flow/gitio.py"))


def test_the_listed_forge_call_is_allowed_in_its_function_only():
    src = "import subprocess\ndef default_runner(argv, *, env):\n    return subprocess.run(argv, env=env)\n"
    assert violations(src, "integrations/forge.py") == []
    assert violations(src, "integrations/gitlab.py")  # the listing names the file too


CHROME_POPEN = ("import subprocess\ndef _run_chrome(chrome, url):\n"
                "    return subprocess.Popen([chrome, '--headless=new', url], start_new_session=True)\n")


@pytest.mark.parametrize("rel", ["flow/render.py", "flow/render_driver.py", "flow/mockup_server.py"])
def test_a_direct_popen_of_chrome_in_the_render_is_refused(rel):
    """Chrome starts only in the render sandbox, from the driver, through the runner's spawn_group."""
    assert violations(CHROME_POPEN, rel)


def test_the_guard_lets_the_allowed_ones_through():
    git = "import subprocess\ndef g():\n    return subprocess.run(['git', 'status'])\n"
    assert violations(git, "flow/gitio.py") == []
    assert violations(git, "flow/other.py")  # a literal git argv is fine only in a fixed-tool file
    ok_cli = "import asyncio\nasync def check():\n    return await asyncio.create_subprocess_exec(exe, 'auth')\n"
    assert violations(ok_cli, "workers/claude.py") == []  # the one function
    driver = "from moshpit import sandbox\ndef drive(job):\n    return sandbox.spawn_group(job, cwd='.', stdout=None)\n"
    assert violations(driver, "flow/mobilecheck.py") == []
    assert violations(driver.replace("drive", "other"), "flow/mobilecheck.py")  # only the driver
    assert violations(driver, "flow/render.py")  # and only in the two drivers
    assert violations(driver, "flow/render_driver.py") == []  # the render driver, inside the render sandbox
    assert violations(driver.replace("drive", "other"), "flow/render_driver.py")
    version = ("from moshpit import sandbox as s\ndef cli_version_line(argv):\n"
               "    return s.run_host_group(argv, cwd='.', env={}, timeout=1, max_output=1)\n")
    assert violations(version, "workers/claude.py") == []
    assert violations(version.replace("cli_version_line", "other"), "workers/claude.py")  # only that function
    hints = "import subprocess\ndef f(p: subprocess.Popen) -> subprocess.CompletedProcess: ...\n"
    assert violations(hints, "x.py") == []  # a type hint starts nothing
    own = "def _run_group(c): ...\n_run_group(1)\n"
    assert violations(own, "flow/acceptance.py") == []  # a function of the file itself, not the runner's


def test_only_run_beside_and_a_setup_command_leave_a_sandbox_in_the_network_it_was_started_in():
    found = []
    for p in sorted(SRC.rglob("*.py")):
        tree = ast.parse(p.read_text())
        parents = _parents(tree)
        found += [(p.relative_to(SRC).as_posix(), _enclosing(n, parents)) for n in ast.walk(tree)
                  if isinstance(n, ast.keyword) and n.arg == "own_network"]
    # build_bwrap only hands it on; run_project_command does it for network="user", which it refuses but for setup
    assert set(found) == {(RUNNER, "_two_boxes"), (RUNNER, "build_bwrap"), (RUNNER, "run_project_command")}
    tree = ast.parse((SRC / RUNNER).read_text())
    run = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "run_project_command")
    assert [ast.unparse(n.value) for n in ast.walk(run)
            if isinstance(n, ast.keyword) and n.arg == "own_network"] == ["network == 'none'"]
