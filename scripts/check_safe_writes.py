"""The write rule and the serve rule of scripts/check-safe-reads.sh.

Write rule: in src/, outside safe_read.py, a call that writes, removes, renames, makes or changes something on a
path follows links in the path. Use write_bytes_under, write_new_under, copyfile_under, unlink_under,
make_dirs_under or rmtree_under from moshpit.safe_read. Serve rule: FileResponse, StaticFiles, send_file, a Response built from a file read, and a
function that reads a file (`open`, `.read_bytes()`, `.read_text()`) and also builds a Response, send a file by
path. Read the bytes with read_bytes_under and return them in a Response.

THIS GUARD IS A TRIPWIRE, NOT THE BOUNDARY. The boundary is the allow list (every site that may touch a path, with
its reason, reviewed by a person) plus the sandbox that an agent's own commands run in. A clean run means that no
spelling this file knows is left unlisted; it does not mean that no write follows a link. The contract of the
guard is this text: what it flags, and the known limits at the end.

A call is matched by the name it resolves to, not by how it is spelled: the imports of a file are read first, so
`from shutil import copy as c`, `import os as o` and `from os import replace` are the same calls as the plain
ones. A call whose mode (`open`, `Path.open`, `gzip.open`, `zipfile.ZipFile`, ...) or flags (`os.open`) the guard
cannot read as a constant counts as a write: it fails closed. That includes a mode that may come in through
`*args` or `**kwargs`. Also flagged: shelve.open and dbm.open unless the flag is "r", sqlite3.connect,
logging file handlers, tempfile calls with a `dir`, the xattr and chflags calls, and Path.copy, move, copy_into,
move_into and rmtree.

A site is allowed only by a line in the allow list (scripts/safe-writes-allowlist.txt):
`path:function:kind: reason`, with kind `write` or `serve`. `function` is the innermost def (or the class, or
`<module>`) that holds the call. Two functions of one name in one file cannot share a line: that is refused. A line
that matches no site is stale: it is reported as a warning.

Known limits (a reviewer reads these; the guard does not see them):
- `getattr(p, "write_text")(...)`, and a bound method kept in a variable (`w = p.write_text; w(x)`).
- A name rebound after the import (`shutil = other`), and an import made through `importlib` or `__import__`.
- A file read in one function and the Response built in another (the bytes passed as an argument or kept on self).
- Code that is run from a string or a file: `eval`, `exec`, `compile`, `runpy`.
- A write made by another program or by native code: `subprocess`, `os.system`, `os.popen`, `os.exec*`,
  `os.spawn*`, `posix_spawn`, `pty`, `ctypes`, `cffi`, `mmap` on a file opened elsewhere, and a file descriptor
  that was opened in another place and is only written here (`os.write(fd, ...)`).
- `Path.replace` and `Path.rename` called with `*args` (they look like `str.replace`); a `.copy(x)` or `.move(x)`
  on an object of another kind is flagged as if it were a Path (a false alarm that goes on the allow list).
- The submodule openers `dbm.dumb.open`, `dbm.gnu.open`, `dbm.ndbm.open`, `dbm.sqlite3.open` (only `dbm.open` and
  `shelve.open` are seen), and the classes `shelve.Shelf` and `shelve.DbfilenameShelf`.
- `Path.copy` and `Path.move` called with `target=`, `follow_symlinks=` or any other keyword (the rule wants exactly
  one positional argument, so that `dict.copy()` and `copy.copy(x)` stay quiet).
- A file read at module level with the Response built in a function: the serve rule pairs a read and a Response in
  one function only.
- A write function passed as a value and called elsewhere (`asyncio.to_thread(shutil.rmtree, p)`, `map(os.unlink, ps)`),
  and names from a star import (`from shutil import *`).
- `Path.open(p, "w")` and `Path.replace(p, t)` called on the class, not on an object.
- Library calls that open a path themselves: `urllib.request.urlretrieve`, `aiofiles.open` and the like.
- This list holds the forms we know. A form that is missing here is not proof that the guard sees it.
- Any file that is not `src/**/*.py`: the UI build, shell scripts, templates, and Python outside src/.

Usage: check_safe_writes.py [root]   exit 0 ok (warnings allowed), 1 unlisted site, 2 cannot run."""

import ast
import os
import pathlib
import sys

LIST = "scripts/safe-writes-allowlist.txt"
SKIP = pathlib.PurePosixPath("src/moshpit/safe_read.py")
KINDS = ("write", "serve")
REASONS = ("pending:", "not agent-writable:", "agent-writable, already safe:")

WRITE_MSG = ("unsafe write in src/: use write_bytes_under, write_new_under, copyfile_under, unlink_under, "
             f"make_dirs_under or rmtree_under from moshpit.safe_read, or add the site to {LIST} with a reason")
SERVE_MSG = ("unsafe serve in src/: read the bytes with read_bytes_under and return them in a Response, or add the "
             f"site to {LIST} with a reason")

# Methods that change the file system whatever the object is (a Path, mostly): matched by attribute name.
METHODS = {"write_text", "write_bytes", "unlink", "mkdir", "touch", "rename", "symlink_to", "hardlink_to", "rmdir",
           "chmod", "lchmod", "extractall", "extract", "copy_into", "move_into", "rmtree"}
# Path.copy(target) and Path.move(target) (Python 3.14): one argument, on an object that is not an imported module.
# dict.copy() and list.copy() take none; copy.copy(x) has an imported module in front.
ONE_ARG_METHODS = {"copy", "move"}
# Functions matched by the name they resolve to.
FUNCS = {f"shutil.{n}" for n in ("copy", "copy2", "copyfile", "copytree", "copymode", "copystat", "move", "rmtree",
                                 "chown", "make_archive", "unpack_archive")}
FUNCS |= {f"os.{n}" for n in ("replace", "rename", "renames", "unlink", "remove", "rmdir", "mkdir", "makedirs",
                              "symlink", "link", "truncate", "removedirs", "chmod", "lchmod", "chown", "lchown",
                              "mkfifo", "mknod", "utime", "setxattr", "removexattr", "chflags", "lchflags")}
FUNCS |= {"sqlite3.connect", "logging.FileHandler", "logging.handlers.RotatingFileHandler",
          "logging.handlers.TimedRotatingFileHandler", "logging.handlers.WatchedFileHandler"}  # they open or make a file
# Openers: name -> position of the mode (or flags). A mode that is absent means read.
OPENERS = {"open": 1, "builtins.open": 1, "io.open": 1, "codecs.open": 1, "gzip.open": 1, "bz2.open": 1,
           "lzma.open": 1, "tarfile.open": 1, "tarfile.TarFile": 1, "zipfile.ZipFile": 1, "os.fdopen": 1,
           "io.FileIO": 1, "gzip.GzipFile": 1, "bz2.BZ2File": 1, "lzma.LZMAFile": 1}
# shelve.open and dbm.open: the `flag` argument (position 1) is "r" for read only; the default "c" creates the file.
DB_OPENERS = {"shelve.open", "dbm.open"}
# tempfile functions and the position of their `dir` argument: a `dir=` puts the file where the caller says.
TEMPS = {"tempfile.mkstemp": 2, "tempfile.mkdtemp": 2, "tempfile.NamedTemporaryFile": 5,
         "tempfile.TemporaryFile": 5, "tempfile.SpooledTemporaryFile": 7, "tempfile.TemporaryDirectory": 2}
WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
WRITE_FLAG_NAMES = {"O_WRONLY", "O_RDWR", "O_CREAT", "O_TRUNC", "O_APPEND"}
SERVE_NAMES = {"FileResponse", "StaticFiles", "send_file", "send_from_directory"}
FILE_READS = {"read_bytes", "read_text", "open"}


def _imports(tree: ast.AST) -> dict[str, str]:
    """Local name -> the dotted name it stands for, from every import in the file (any scope)."""
    names: dict[str, str] = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                names[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
        elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
            for a in n.names:
                names[a.asname or a.name] = f"{n.module}.{a.name}"
    return names


UNKNOWN = ast.Starred(value=ast.Name(id="_", ctx=ast.Load()), ctx=ast.Load())  # "an argument the guard cannot read"


def _arg(call: ast.Call, pos: int, kw: str) -> ast.expr | None:
    """The argument at `pos` or named `kw`; None when it is not given; UNKNOWN when a `*args` at or before `pos`
    or a `**kwargs` could be carrying it (the caller treats that as not a constant, so as a write)."""
    if any(isinstance(a, ast.Starred) for a in call.args[:pos + 1]):
        return UNKNOWN
    if len(call.args) > pos:
        return call.args[pos]
    named = next((k.value for k in call.keywords if k.arg == kw), None)
    if named is None and any(k.arg is None for k in call.keywords):
        return UNKNOWN
    return named


def _mode_writes(node: ast.expr | None) -> bool:
    """A mode that writes, or one the guard cannot read (not a text constant). An absent mode is a read."""
    if node is None:
        return False
    return not (isinstance(node, ast.Constant) and isinstance(node.value, str)) or any(c in node.value for c in "wax+")


class _Scan(ast.NodeVisitor):
    def __init__(self, names: dict[str, str]) -> None:
        self.names = names
        self.scope: list[tuple[str, int]] = []  # (name, id of the def node)
        self.hits: list[tuple[str, str, int, int, str]] = []  # kind, function, def id, line, what

    # -- names -------------------------------------------------------------------------------------------
    def _qual(self, node: ast.AST) -> str | None:
        """The dotted name of a Name or an attribute chain on one, through the file's imports; else None."""
        if isinstance(node, ast.Name):
            return self.names.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            base = self._qual(node.value)
            return f"{base}.{node.attr}" if base else None
        return None

    def _imported_root(self, node: ast.AST) -> bool:
        while isinstance(node, ast.Attribute):
            node = node.value
        return isinstance(node, ast.Name) and node.id in self.names

    def _flags_write(self, node: ast.expr | None) -> bool:
        """`os.open` flags that write, or that the guard cannot read as `os.O_*` names and numbers."""
        if node is None:
            return True
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            return self._flags_write(node.left) or self._flags_write(node.right)
        if isinstance(node, ast.Constant) and isinstance(node.value, int):
            return bool(node.value & WRITE_FLAGS)
        q = self._qual(node) if isinstance(node, ast.Name | ast.Attribute) else None
        if q and q.startswith("os.O_"):
            return q[3:] in WRITE_FLAG_NAMES
        return True

    # -- what a call is ----------------------------------------------------------------------------------
    def _write_kind(self, call: ast.Call) -> str | None:
        f = call.func
        q = self._qual(f)
        if q in OPENERS:
            return f"{q} for write" if _mode_writes(_arg(call, OPENERS[q], "mode")) else None
        if q == "os.open":
            return "os.open for write" if self._flags_write(_arg(call, 1, "flags")) else None
        if q in DB_OPENERS:
            flag = _arg(call, 1, "flag")
            read_only = isinstance(flag, ast.Constant) and flag.value == "r"
            return None if read_only else f"{q} for write"
        if q in TEMPS:
            unreadable = any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords)
            has_dir = any(k.arg == "dir" for k in call.keywords) or len(call.args) > TEMPS[q]
            return f"{q} with dir" if has_dir or unreadable else None
        if q in FUNCS:
            return q
        if not isinstance(f, ast.Attribute):
            return None
        if f.attr == "open":  # Path.open and its like: the mode is the first argument
            if self._imported_root(f):  # a module's own open (webbrowser.open, Image.open): not a file mode
                return None
            return ".open for write" if _mode_writes(_arg(call, 0, "mode")) else None
        if f.attr == "replace" and ((len(call.args) == 1 and not call.keywords)  # Path.replace; str.replace has two
                                    or any(k.arg == "target" for k in call.keywords)):
            return ".replace"
        if f.attr in ONE_ARG_METHODS and len(call.args) == 1 and not call.keywords and not self._imported_root(f):
            return f".{f.attr}"
        return f".{f.attr}" if f.attr in METHODS else None

    def _is_file_read(self, call: ast.Call) -> bool:
        """An open, or a `.read_bytes()` / `.read_text()` call: a file taken in by path."""
        q = self._qual(call.func)
        return q in OPENERS or (isinstance(call.func, ast.Attribute) and call.func.attr in FILE_READS)

    def _is_response(self, call: ast.Call) -> bool:
        q = self._qual(call.func) or ""
        return q.rsplit(".", 1)[-1].endswith("Response")

    def _reads_a_file(self, node: ast.AST) -> bool:
        return any(isinstance(n, ast.Call) and self._is_file_read(n) for n in ast.walk(node))

    # -- visiting ----------------------------------------------------------------------------------------
    def _here(self) -> tuple[str, int]:
        return self.scope[-1] if self.scope else ("<module>", 0)

    def _def(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> None:
        if not isinstance(node, ast.ClassDef):
            calls = [n for n in ast.walk(node) if isinstance(n, ast.Call)]
            if any(self._is_file_read(c) for c in calls) and any(self._is_response(c) for c in calls):
                self.hits.append(("serve", node.name, id(node), node.lineno, "a file read and a Response in one function"))
        self.scope.append((node.name, id(node)))
        self.generic_visit(node)
        self.scope.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _def  # noqa: N815

    def visit_Call(self, node: ast.Call) -> None:  # noqa: N802
        name, ident = self._here()
        what = self._write_kind(node)
        if what:
            self.hits.append(("write", name, ident, node.lineno, what))
        if self._is_response(node) and any(self._reads_a_file(a) for a in (*node.args, *(k.value for k in node.keywords))):
            self.hits.append(("serve", name, ident, node.lineno, "a Response built from a file read"))
        self.generic_visit(node)

    def _ref(self, node: ast.AST, q: str | None) -> None:
        if q and q.rsplit(".", 1)[-1] in SERVE_NAMES:
            name, ident = self._here()
            self.hits.append(("serve", name, ident, node.lineno, q.rsplit(".", 1)[-1]))

    def visit_Name(self, node: ast.Name) -> None:  # noqa: N802
        self._ref(node, self.names.get(node.id, node.id))

    def visit_Attribute(self, node: ast.Attribute) -> None:  # noqa: N802
        self._ref(node, node.attr)
        self.generic_visit(node)


def _fail(msg: str) -> int:
    print(msg)
    return 2


def _allowed(root: pathlib.Path) -> dict[tuple[str, str, str], bool] | str:
    """(path, function, kind) -> seen; or the message of the first bad line."""
    out: dict[tuple[str, str, str], bool] = {}
    f = root / LIST
    if not f.is_file():
        return out
    for line in f.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = [p.strip() for p in line.split(":", 3)]
        if len(parts) != 4 or not all(parts) or parts[2] not in KINDS:
            return f"{LIST}: '{line}' needs 'path:function:kind: reason' (kind is write or serve)"
        if not parts[3].startswith(REASONS):
            return f"{LIST}: '{line}': reason must start with one of: {', '.join(REASONS)}"
        out[(parts[0], parts[1], parts[2])] = False
    return out


def main(argv: list[str]) -> int:
    root = pathlib.Path(argv[1] if len(argv) > 1 else ".")
    allowed = _allowed(root)
    if isinstance(allowed, str):
        return _fail(allowed)
    bad: list[str] = []
    kinds: set[str] = set()
    for f in sorted((root / "src").rglob("*.py")):
        rel = f.relative_to(root).as_posix()
        if rel == SKIP.as_posix() or "__pycache__" in f.parts:
            continue
        try:
            tree = ast.parse(f.read_bytes(), filename=rel)
        except SyntaxError:
            return _fail(f"{rel}: cannot be parsed")
        scan = _Scan(_imports(tree))
        scan.visit(tree)
        defs: dict[tuple[str, str], dict[int, int]] = {}  # (function, kind) -> def id -> first line
        for kind, func, ident, line, what in scan.hits:
            key = (rel, func, kind)
            if key in allowed:
                allowed[key] = True
                defs.setdefault((func, kind), {}).setdefault(ident, line)
                continue
            bad.append(f"{rel}:{line}: {func}: {what}")
            kinds.add(kind)
        for (func, kind), by_def in sorted(defs.items()):
            if len(by_def) > 1:  # one line cannot tell two functions of one name apart
                lines = ", ".join(f"{rel}:{n}: {func}:" for n in sorted(by_def.values()))
                bad.append(f"{lines} two functions named {func} hold {kind} sites: rename one, the allow list matches by name")
                kinds.add(kind)
    for (path, func, kind), seen in allowed.items():
        if not seen:
            print(f"warning: {LIST}: '{path}:{func}:{kind}' matches no site; remove the line")
    if bad:
        print("\n".join(bad))
        for k in KINDS:
            if k in kinds:
                print(WRITE_MSG if k == "write" else SERVE_MSG)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
