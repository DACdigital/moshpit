"""Only the runner module (src/moshpit/sandbox.py) may import what starts a process. Structural, not a list of calls:
an import that is not allowed fails, however the call is spelled later. Every other file that imports subprocess is a
listed exception with a reason. The same modules are forbidden by an import-linter contract in pyproject.toml (run
`uv run lint-imports`; CI runs it next to pytest). `PATTERNS` shows that the AST check sees the known tricks."""

import ast
import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "moshpit"
RUNNER = "sandbox.py"
FORBIDDEN = {"subprocess", "pty", "ctypes", "_posixsubprocess", "multiprocessing", "pydoc", "webbrowser", "posix",
             "runpy", "cffi", "builtins",
             "code", "pdb", "timeit", "pickle"}  # each runs code it is handed (pickle through __reduce__)
# Forbidden module names that are also everyday attribute names (`e.code`): the import is flagged, not `x.code`.
COMMON_ATTRS = {"code"}
# Not modules the import-linter contract can name: builtins is compiled into the interpreter. The AST check covers it.
NOT_IN_CONTRACT = {"builtins"}
OS_LIKE = {"os", "posix", "nt"}
OS_ATTRS = {"os", "_os"}  # `shutil.os.system`: a module that imported os hands it on
OS_START = re.compile(r"(system|popen|exec\w*|spawn\w*|posix_spawn\w*|fork\w*)$")
# Starters that sit in modules nobody can forbid (asyncio, concurrent.futures): flagged by name, however reached.
STARTER = re.compile(r"(create_subprocess_\w+|subprocess_exec|subprocess_shell|ProcessPoolExecutor"
                     r"|run_process|open_process|to_process"  # anyio
                     r"|_make_subprocess_transport|\w*SubprocessTransport)$")  # the asyncio loop internals
CODE_RUNNERS = ("exec", "eval", "__import__", "compile")
NAME_GETTERS = {"attrgetter", "methodcaller"}  # `operator.attrgetter('system')(os)`: a name lookup the AST cannot follow
# file -> (the modules it may import, or the dotted starter calls it may make; why). Each is a file that starts only a
# fixed tool of moshpit's own or names a subprocess type; the old call guard (test_project_command_guard.py) still
# checks what each one starts.
EXCEPTIONS = {
    "workers/claude.py": ({"asyncio.create_subprocess_exec"},
                          "`claude auth status`: the CLI of the runs and a fixed argv, before any agent runs"),
    "gitsafe.py": ({"subprocess"}, "pinned git calls"),
    "netguard.py": ({"ctypes"}, "getifaddrs of the C library, to read this machine's addresses; it starts nothing"),
    "setup_guard.py": ({"ctypes", "os.execvp"}, "kernel calls Python lacks; then, inside the sandbox, the setup "
                                                "command takes its place"),
    "workers/runspace.py": ({"ctypes"}, "pidfd_open and pidfd_send_signal, which uv's Python lacks; it starts nothing"),
    "upload_pack_wrapper.py": ({"subprocess"}, "git starts it for the import: it runs the sandbox command moshpit built"),
    "flow/gitio.py": ({"subprocess"}, "git on the main repo"),
    "flow/hygiene.py": ({"subprocess"}, "git reads"),
    "flow/codemap.py": ({"subprocess"}, "git reads"),
    "template.py": ({"subprocess"}, "git init and git on the new repo"),
    "gates/autonomy.py": ({"subprocess"}, "git reads"),
    "gates/approvals.py": ({"subprocess"}, "git rev-parse"),
    "integrations/push.py": ({"subprocess"}, "git push"),
    "integrations/review_post.py": ({"subprocess"}, "git remote and branch reads"),
    "integrations/forge.py": ({"subprocess"}, "gh and glab argv built in the file"),
    "api.py": ({"subprocess"}, "only the CalledProcessError name, no call"),
    "flow/mobilecheck.py": ({"subprocess"}, "only the Popen type hint; the driver runs via the sandbox"),
    "folder_dialog.py": ({"subprocess"}, "the desktop folder dialog (gdbus, zenity, kdialog): fixed argv, no shell, "
                                         "no project or user text"),
}


def _root(name: str) -> str:
    return name.split(".")[0]


def violations(source: str, rel: str) -> list[str]:
    """Every structural way `source` (the file `rel` under src/moshpit) can start a process outside the runner."""
    if rel == RUNNER:
        return []
    allowed = EXCEPTIONS.get(rel, (set(), ""))[0]
    tree = ast.parse(source)
    os_names = set(OS_LIKE)
    bad = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                if a.name in OS_LIKE and a.asname:
                    os_names.add(a.asname)
                if _root(a.name) in FORBIDDEN and _root(a.name) not in allowed:
                    bad.append(f"{rel}:{n.lineno} import {a.name}")
                if "to_process" in a.name.split("."):  # import anyio.to_process
                    bad.append(f"{rel}:{n.lineno} import {a.name}")
        elif isinstance(n, ast.ImportFrom):
            mod = n.module or ""
            if "to_process" in mod.split("."):  # from anyio.to_process import run_sync
                bad.append(f"{rel}:{n.lineno} from {mod} import ...")
            if _root(mod) in FORBIDDEN and _root(mod) not in allowed:
                bad.append(f"{rel}:{n.lineno} from {mod} import ...")
            for a in n.names:
                if _root(a.name) in FORBIDDEN and _root(a.name) not in allowed:  # `from moshpit.gitsafe import subprocess`
                    bad.append(f"{rel}:{n.lineno} from {mod} import {a.name}")
                if mod in OS_LIKE and (a.name == "*" or OS_START.match(a.name)):
                    bad.append(f"{rel}:{n.lineno} from {mod} import {a.name}")
                if a.name in OS_ATTRS | NAME_GETTERS:  # `from shutil import os as o`, `from tempfile import _os`
                    bad.append(f"{rel}:{n.lineno} from {mod} import {a.name}")
                if STARTER.match(a.name) and f"{mod}.{a.name}" not in allowed:
                    bad.append(f"{rel}:{n.lineno} from {mod} import {a.name}")
                if a.name in CODE_RUNNERS or a.name == "import_module":
                    bad.append(f"{rel}:{n.lineno} from {mod} import {a.name}")
    grew = True
    while grew:  # `o = os`: the new name is os too
        before = len(os_names)
        for n in ast.walk(tree):
            if isinstance(n, ast.Assign) and isinstance(n.value, ast.Name) and n.value.id in os_names:
                os_names |= {t.id for t in n.targets if isinstance(t, ast.Name)}
        grew = len(os_names) > before
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute):
            on_os = isinstance(n.value, ast.Name) and n.value.id in os_names
            if on_os and (OS_START.match(n.attr) or n.attr == "__dict__") and ast.unparse(n) not in allowed:
                bad.append(f"{rel}:{n.lineno} os.{n.attr}")
            elif n.attr in OS_ATTRS or n.attr in NAME_GETTERS:
                bad.append(f"{rel}:{n.lineno} .{n.attr} reached through another object")  # shutil.os.system
            elif STARTER.match(n.attr) and ast.unparse(n) not in allowed:
                bad.append(f"{rel}:{n.lineno} {ast.unparse(n)}")  # asyncio.create_subprocess_*, loop.subprocess_*
            elif (n.attr in FORBIDDEN - COMMON_ATTRS
                  and not (isinstance(n.value, ast.Name) and n.value.id == "asyncio")):
                bad.append(f"{rel}:{n.lineno} .{n.attr} reached through another object")  # `sandbox.subprocess.run`
        elif isinstance(n, ast.Name) and n.id == "__builtins__":
            bad.append(f"{rel}:{n.lineno} __builtins__")
        elif isinstance(n, ast.Subscript) and ast.unparse(n.value) == "sys.modules":
            bad.append(f"{rel}:{n.lineno} sys.modules[...]")
        elif isinstance(n, ast.Call):
            f = ast.unparse(n.func)
            last = f.rpartition(".")[2]
            first = n.args[0] if n.args else None
            literal = isinstance(first, ast.Constant) and isinstance(first.value, str)
            if f in CODE_RUNNERS or last == "__import__":
                bad.append(f"{rel}:{n.lineno} {f}()")
            elif last == "import_module" and (not literal or _root(first.value) in FORBIDDEN | OS_LIKE):  # type: ignore[union-attr]
                bad.append(f"{rel}:{n.lineno} {f} of a name that is not a safe literal")
            elif f in ("getattr", "vars") and first is not None and ast.unparse(first) in os_names:
                second = n.args[1] if len(n.args) > 1 else None
                if f == "vars" or not (isinstance(second, ast.Constant) and not OS_START.match(str(second.value))):
                    bad.append(f"{rel}:{n.lineno} {f}(os, ...)")
    return bad


def test_the_runner_module_exists():
    assert (SRC / RUNNER).is_file()


def test_nothing_outside_the_runner_and_the_listed_files_imports_a_process_starter():
    bad = []
    for p in sorted(SRC.rglob("*.py")):
        bad += violations(p.read_text(), p.relative_to(SRC).as_posix())
    assert not bad, f"only sandbox.py may start processes; a new exception needs a reason in EXCEPTIONS: {bad}"


def test_the_exceptions_are_real_and_still_needed():
    for rel, (mods, why) in EXCEPTIONS.items():
        assert why and (SRC / rel).is_file(), rel
        tree = ast.parse((SRC / rel).read_text())
        imported = {_root(a.name) for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        imported |= {_root(n.module or "") for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        calls = {ast.unparse(n) for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        assert {m for m in mods if "." not in m} <= imported, f"{rel} no longer imports {mods}: drop the exception"
        assert {m for m in mods if "." in m} <= calls, f"{rel} no longer calls {mods}: drop the exception"


def test_a_listed_start_allows_only_itself():
    assert violations("import os\nos.execvp('a', [])\n", "setup_guard.py") == []
    assert violations("import os\nos.system('a')\n", "setup_guard.py")
    assert violations("import os\nos.execvp('a', [])\n", "netguard.py")


def test_the_import_linter_contract_lists_the_same_exceptions():
    cfg = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["importlinter"]
    contract = cfg["contracts"][0]
    assert contract["type"] == "forbidden" and contract["source_modules"] == ["moshpit"]
    assert set(contract["forbidden_modules"]) == FORBIDDEN - NOT_IN_CONTRACT
    listed = {tuple(s.strip() for s in e.split("->")) for e in contract["ignored_imports"]}
    runner = {("moshpit.sandbox", "subprocess")}
    mine = {("moshpit." + rel[:-3].replace("/", "."), m) for rel, (mods, _) in EXCEPTIONS.items() for m in mods
            if m in FORBIDDEN}  # a listed call (asyncio.create_subprocess_exec) is not an import
    assert listed - runner == mine


# The check itself: each snippet must be flagged in an ordinary module. ------------------------------------------------

PATTERNS = {
    "import subprocess": "import subprocess\n",
    "import as": "import subprocess as sp\n",
    "from import": "from subprocess import run\n",
    "dotted import": "import multiprocessing.pool\n",
    "pty": "import pty\n",
    "ctypes": "import ctypes\nctypes.CDLL(None).system(b'x')\n",
    "_posixsubprocess": "from _posixsubprocess import fork_exec\n",
    "re-export import": "from moshpit.gitsafe import subprocess\n",
    "re-export attribute": "from moshpit import sandbox\nsandbox.subprocess.run(c)\n",
    "pydoc": "import pydoc\npydoc.pipepager('x', 'sh')\n",
    "webbrowser": "import webbrowser\nwebbrowser.open(u)\n",
    "from os import system": "from os import system\n",
    "from os import execv": "from os import execv\n",
    "os.system": "import os\nos.system(c)\n",
    "os alias popen": "import os as o\no.popen(c)\n",
    "os.posix_spawn": "import os\nos.posix_spawnp('sh', ['sh'], {})\n",
    "os.fork": "import os\nos.fork()\n",
    "getattr os": "import os\ngetattr(os, 'system')(c)\n",
    "getattr os dynamic": "import os\ngetattr(os, name)(c)\n",
    "vars os": "import os\nvars(os)['system'](c)\n",
    "sys.modules": "import sys\nsys.modules['subprocess'].run(c)\n",
    "__import__": "__import__('os').system(c)\n",
    "__import__ literal": "x = __import__('re')\n",
    "import_module dynamic": "import importlib\nimportlib.import_module(name)\n",
    "import_module dangerous": "import importlib\nimportlib.import_module('subprocess')\n",
    "importlib.__import__": "import importlib\nimportlib.__import__(name)\n",
    "exec": "exec(code)\n",
    "eval": "eval(code)\n",
    "posix": "import posix\nposix.system(c)\n",
    "from posix": "from posix import posix_spawnp\n",
    "builtins.__import__": "import builtins\nbuiltins.__import__(n)\n",
    "getattr __builtins__": "getattr(__builtins__, '__import__')(n)\n",
    "builtins.exec": "import builtins\nbuiltins.exec(c)\n",
    "builtins.eval": "import builtins\nbuiltins.eval(c)\n",
    "getattr builtins": "import builtins\ngetattr(builtins, 'exec')(c)\n",
    "from builtins import": "from builtins import exec as run\nrun(c)\n",
    "star from os": "from os import *\nsystem(c)\n",
    "star from posix": "from posix import *\n",
    "os.__dict__": "import os\nos.__dict__['system'](c)\n",
    "runpy": "import runpy\nrunpy.run_path(p)\n",
    "cffi": "import cffi\n",
    "asyncio.create_subprocess_exec": "import asyncio\nasyncio.create_subprocess_exec('sh')\n",
    "asyncio.create_subprocess_shell": "import asyncio\nasyncio.create_subprocess_shell(c)\n",
    "from asyncio import create_subprocess_exec": "from asyncio import create_subprocess_exec\n",
    "from asyncio import create_subprocess_shell": "from asyncio import create_subprocess_shell\n",
    "loop.subprocess_shell": "loop.subprocess_shell(factory, c)\n",
    "loop.subprocess_exec": "loop.subprocess_exec(factory, 'sh')\n",
    "ProcessPoolExecutor": "import concurrent.futures\nconcurrent.futures.ProcessPoolExecutor()\n",
    "from concurrent.futures import ProcessPoolExecutor": "from concurrent.futures import ProcessPoolExecutor\n",
    "from importlib import import_module": "from importlib import import_module\nimport_module(n)\n",
    "import_module under another name": "from importlib import import_module as im\nim(n)\n",
    "os alias by assignment": "import os\no = os\no.system(c)\n",
    "anyio.run_process": "import anyio\nanyio.run_process(c)\n",
    "anyio.open_process": "import anyio\nanyio.open_process(c)\n",
    "from anyio import run_process": "from anyio import run_process\n",
    "from anyio import open_process": "from anyio import open_process\n",
    "anyio.to_process.run_sync": "import anyio\nanyio.to_process.run_sync(f)\n",
    "from anyio import to_process": "from anyio import to_process\n",
    "from anyio.to_process import run_sync": "from anyio.to_process import run_sync\n",
    "import anyio.to_process": "import anyio.to_process\n",
    "import_module os": "import importlib\nimportlib.import_module('os').system(c)\n",
    "import_module posix": "import importlib\nimportlib.import_module('posix').system(c)\n",
    "import_module nt": "import importlib\nimportlib.import_module('nt').system(c)\n",
    "import_module pty": "import importlib\nimportlib.import_module('pty').spawn(c)\n",
    "import_module subprocess": "from importlib import import_module\nimport_module('subprocess').run(c)\n",
    "shutil.os": "import shutil\nshutil.os.system(c)\n",
    "pathlib.os": "import pathlib\npathlib.os.system(c)\n",
    "tempfile._os": "import tempfile\ntempfile._os.system(c)\n",
    "from shutil import os as": "from shutil import os as o\no.system(c)\n",
    "from tempfile import _os": "from tempfile import _os\n_os.system(c)\n",
    "loop._make_subprocess_transport": "loop._make_subprocess_transport(p, ['sh'], False, None, None, None, 0)\n",
    "from asyncio.unix_events import _UnixSubprocessTransport":
        "from asyncio.unix_events import _UnixSubprocessTransport\n",
    "unix_events._UnixSubprocessTransport": "import asyncio.unix_events as u\nu._UnixSubprocessTransport(loop, ['sh'])\n",
    "code": "import code\ncode.InteractiveInterpreter().runsource(c)\n",
    "from code import": "from code import InteractiveConsole\n",
    "pdb": "import pdb\npdb.run(c)\n",
    "timeit": "import timeit\ntimeit.timeit(c)\n",
    "pickle": "import pickle\npickle.loads(b)\n",
    "from pickle import loads": "from pickle import loads\n",
    "operator.attrgetter": "import operator\nimport os\noperator.attrgetter('system')(os)(c)\n",
    "from operator import attrgetter": "from operator import attrgetter as g\nimport os\ng('system')(os)(c)\n",
    "operator.methodcaller": "import operator\nimport os\noperator.methodcaller('system', c)(os)\n",
}


@pytest.mark.parametrize("name", sorted(PATTERNS))
def test_the_check_flags(name):
    assert violations(PATTERNS[name], "mod.py"), name


def test_the_check_lets_the_allowed_ones_through():
    assert violations("import subprocess\nsubprocess.run(['git'])\n", "sandbox.py") == []  # the runner
    assert violations("import subprocess\n", "gitsafe.py") == []  # a listed file, for the module listed
    assert violations("import pty\n", "gitsafe.py")  # but not for another one
    assert violations("import subprocess\n", "flow/other.py")  # nor is a file that is not listed
    assert violations("import os\nos.killpg(1, 9)\nos.getppid()\n", "mod.py") == []
    assert violations("import importlib\nimportlib.import_module('json')\n", "mod.py") == []
    assert violations("import asyncio\nasyncio.subprocess.PIPE\n", "mod.py") == []  # a flag, not a starter
    assert violations("import posixpath\nposixpath.join('a', 'b')\n", "mod.py") == []  # not the posix module
    assert violations("import re\nre.compile('x')\n", "mod.py") == []  # not the builtin compile
    assert violations("from concurrent.futures import ThreadPoolExecutor\n", "mod.py") == []
    assert violations("import operator\noperator.itemgetter(0)\n", "mod.py") == []  # only the name getters
    assert violations("import asyncio\nasyncio.SubprocessProtocol\n", "mod.py") == []  # a base class, not a transport


@pytest.mark.parametrize("rel", ["flow/render.py", "flow/render_driver.py", "flow/mockup_server.py"])
def test_the_render_files_may_not_import_a_process_starter(rel):
    """The render starts Chrome only in its sandbox, through the runner: none of its files is a listed exception."""
    assert violations("import subprocess\n", rel)
    assert rel not in EXCEPTIONS


def test_a_listed_call_is_allowed_in_its_file_only():
    src = "import asyncio\nasyncio.create_subprocess_exec('claude')\n"
    assert violations(src, "workers/claude.py") == []
    assert violations(src, "workers/other.py")
    assert violations("import asyncio\nasyncio.create_subprocess_shell(c)\n", "workers/claude.py")
