"""The write rule and the serve rule of scripts/check-safe-reads.sh.

Write rule: in src/, outside safe_read.py, a call that writes, removes, renames or makes something on a path follows
links in the path. Use write_bytes_under, write_new_under, copyfile_under or unlink_under from moshpit.safe_read.
Serve rule: FileResponse, StaticFiles, send_file, and a function that opens a file and builds a Response, send a
file by path. Read the bytes with read_bytes_under and return them in a Response.

A site is allowed only by a line in the allow list: `path:function: reason`. `function` is the innermost def (or
the class, or `<module>`) that holds the call. A line that matches no site is stale: it is reported as a warning.

Usage: check_safe_writes.py [root]   exit 0 ok (warnings allowed), 1 unlisted site, 2 cannot run."""

import ast
import pathlib
import sys

LIST = "scripts/safe-writes-allowlist.txt"
SKIP = pathlib.PurePosixPath("src/moshpit/safe_read.py")

WRITE_MSG = ("unsafe write in src/: use write_bytes_under, write_new_under, copyfile_under or unlink_under from "
             f"moshpit.safe_read, or add the site to {LIST} with a reason")
SERVE_MSG = ("unsafe serve in src/: read the bytes with read_bytes_under and return them in a Response, or add the "
             f"site to {LIST} with a reason")

ALWAYS = {"write_text", "write_bytes", "unlink", "mkdir", "touch", "rename", "symlink_to", "hardlink_to"}
SHUTIL = {"copy", "copy2", "copyfile", "copytree", "copymode", "copystat", "move", "rmtree"}
OS = {"replace", "rename", "renames", "unlink", "remove", "rmdir", "mkdir", "makedirs", "symlink", "link",
      "truncate", "removedirs"}
OS_WRITE_FLAGS = {"O_WRONLY", "O_RDWR", "O_CREAT", "O_TRUNC", "O_APPEND"}
SERVE_NAMES = {"FileResponse", "StaticFiles", "send_file"}


def _mode_writes(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and any(c in node.value for c in "wax+")


def _is_open(call: ast.Call) -> bool:
    f = call.func
    return (isinstance(f, ast.Name) and f.id == "open") or (
        isinstance(f, ast.Attribute) and f.attr == "open" and not (isinstance(f.value, ast.Name) and f.value.id == "os"))


def _write_kind(call: ast.Call) -> str | None:
    f = call.func
    if isinstance(f, ast.Name) and f.id == "open":
        mode = call.args[1] if len(call.args) > 1 else next((k.value for k in call.keywords if k.arg == "mode"), None)
        return "open for write" if _mode_writes(mode) else None
    if not isinstance(f, ast.Attribute):
        return None
    owner = f.value.id if isinstance(f.value, ast.Name) else None
    if owner == "shutil" and f.attr in SHUTIL:
        return f"shutil.{f.attr}"
    if owner == "os":
        if f.attr in OS:
            return f"os.{f.attr}"
        if f.attr == "open":
            flags = {n.attr if isinstance(n, ast.Attribute) else n.id for a in call.args[1:2] for n in ast.walk(a)
                     if isinstance(n, ast.Attribute | ast.Name)}
            return "os.open for write" if flags & OS_WRITE_FLAGS else None
        return None
    if f.attr == "open":  # Path.open(mode)
        mode = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "mode"), None)
        return "open for write" if _mode_writes(mode) else None
    if f.attr == "replace" and len(call.args) == 1 and not call.keywords:  # Path.replace; str.replace takes two
        return ".replace"
    if f.attr in ALWAYS:
        return f".{f.attr}"
    return None


def _called(node: ast.AST, pred) -> bool:
    return any(isinstance(n, ast.Call) and pred(n) for n in ast.walk(node))


def _is_response(call: ast.Call) -> bool:
    f = call.func
    name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
    return name.endswith("Response")


class _Scan(ast.NodeVisitor):
    def __init__(self) -> None:
        self.scope: list[str] = []
        self.hits: list[tuple[str, str, int, str]] = []  # kind, function, line, what

    def _here(self) -> str:
        return self.scope[-1] if self.scope else "<module>"

    def _def(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        if _called(node, _is_open) and _called(node, _is_response):
            self.hits.append(("serve", node.name, node.lineno, "open feeding a Response"))
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = _def  # noqa: N815

    def visit_ClassDef(self, node: ast.ClassDef) -> None:  # noqa: N802
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_Call(self, node: ast.Call) -> None:  # noqa: N802
        what = _write_kind(node)
        if what:
            self.hits.append(("write", self._here(), node.lineno, what))
        self.generic_visit(node)

    def _name(self, node: ast.AST, name: str) -> None:
        if name in SERVE_NAMES:
            self.hits.append(("serve", self._here(), node.lineno, name))

    def visit_Name(self, node: ast.Name) -> None:  # noqa: N802
        self._name(node, node.id)

    def visit_Attribute(self, node: ast.Attribute) -> None:  # noqa: N802
        self._name(node, node.attr)
        self.generic_visit(node)


def _allowed(root: pathlib.Path) -> dict[tuple[str, str], bool]:
    """(path, function) -> seen. A malformed line stops the check (exit 2)."""
    out: dict[tuple[str, str], bool] = {}
    f = root / LIST
    if not f.is_file():
        return out
    for line in f.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = [p.strip() for p in line.split(":", 2)]
        if len(parts) != 3 or not all(parts):
            print(f"{LIST}: '{line}' needs 'path:function: reason'")
            sys.exit(2)
        out[(parts[0], parts[1])] = False
    return out


def main(argv: list[str]) -> int:
    root = pathlib.Path(argv[1] if len(argv) > 1 else ".")
    allowed = _allowed(root)
    bad: list[str] = []
    kinds: set[str] = set()
    for f in sorted((root / "src").rglob("*.py")):
        rel = f.relative_to(root).as_posix()
        if rel == SKIP.as_posix() or "__pycache__" in f.parts:
            continue
        try:
            tree = ast.parse(f.read_bytes(), filename=rel)
        except SyntaxError:
            print(f"{rel}: cannot be parsed")
            return 2
        scan = _Scan()
        scan.visit(tree)
        for kind, func, line, what in scan.hits:
            if (rel, func) in allowed:
                allowed[(rel, func)] = True
                continue
            bad.append(f"{rel}:{line}: {func}: {what}")
            kinds.add(kind)
    for (path, func), seen in allowed.items():
        if not seen:
            print(f"warning: {LIST}: '{path}:{func}' matches no site; remove the line")
    if bad:
        print("\n".join(bad))
        for k in ("write", "serve"):
            if k in kinds:
                print(WRITE_MSG if k == "write" else SERVE_MSG)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
