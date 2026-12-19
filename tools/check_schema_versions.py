"""Schema versions follow merge order: a PR's migrations must be above the base branch's SCHEMA_VERSION.

Run: python tools/check_schema_versions.py [--base origin/main] [--head REF] [--repo DIR] [--path src/moshpit/db.py]

init_db only runs migrations when the stored version is below SCHEMA_VERSION. A migration labelled with a
version that main already has is never run on existing databases.

The file is parsed, not imported. A migration version is a label in src/moshpit/db.py, in `_add_columns` and
`_widen_checks`: a `# vN` comment, or `vN adds` / `vN added` in the docstring. A new migration is a new label or a new
(table, column) row in `_add_columns`. Checks, against the base tip:
- SCHEMA_VERSION is not lower than the base's.
- A label is not repeated within one docstring, or among the comments of one function.
- New labels are above the base's SCHEMA_VERSION, with no gap, and reach SCHEMA_VERSION.
- SCHEMA_VERSION is raised when the schema changed: a new label or column row, a changed `_widen_checks` `wanted`
  marker, or a changed statement in schema.sql (`--schema-path`; comments and whitespace are ignored, quoted text is
  not; a CREATE TRIGGER body is one statement).
- schema.sql must have statements on both sides, or the tool exits 2.
- SCHEMA_VERSION is not raised without such a change. With no new label the raise is exactly +1.
- A docstring sentence is new only when its label is not among the base's, or the number of sentences for that label
  rises. Rewording a sentence is not a migration.
- schema.sql: `--` and `/* */` comments are dropped outside quotes. An unterminated string or `/*`, or a trigger
  `BEGIN` with no `END`, exits 2.
- `_add_columns` must be found and yield rows, or the tool exits 2.
The check proves a bump, not that the change reaches existing databases: an `IF NOT EXISTS` object whose body changed
still needs a DROP or `_widen_checks`.
It passes when nothing schema-related changed. Old history has unlabelled bumps (v6, v17 and v22 were
real ones), so it is not required to be contiguous: only the new part is.
Head defaults to the file in the working tree. Exit 0: ok. Exit 1: problems. Exit 2: the tool could not run.
"""

import argparse
import ast
import io
import re
import subprocess
import sys
import tokenize
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

FUNCTIONS = ("_add_columns", "_widen_checks", "_widen_gates")  # _widen_gates: the old name of _widen_checks
ENTRY_RE = re.compile(r"\bv(\d+)\s+(?:adds?|added)\b.*?\.(?=\s|$)")
COMMENT_RE = re.compile(r"#\s*v(\d+)\b")


class CannotParse(Exception):
    pass


@dataclass
class Schema:
    version: int
    labels: set[int] = field(default_factory=set)
    repeated: set[int] = field(default_factory=set)  # labelled twice in one place
    columns: dict[str, int | None] = field(default_factory=dict)  # "table.column" -> the label on its own line, if any
    entries: Counter[int] = field(default_factory=Counter)  # docstring sentences "vN adds ...", counted per label
    rows: set[tuple[str, str, str]] = field(default_factory=set)  # (table, column, declaration) of _add_columns
    wanted: dict[str, tuple[str, ...]] = field(default_factory=dict)  # the `wanted` markers of _widen_checks


def statements(sql: str) -> frozenset[str]:
    """schema.sql as a set of statements.

    A scanner, not a regex. `--` comments are dropped and whitespace is collapsed, both only outside quotes: text in
    '...' or "..." is kept as written (`''` is an escaped quote). A statement ends at a `;` outside quotes and outside
    the BEGIN ... END body of a CREATE TRIGGER (a CASE ... END inside the body does not end it).
    """
    out: set[str] = set()
    buf: list[str] = []
    words: list[str] = []  # the words of the current statement, upper-case, outside quotes
    word: list[str] = []
    space = False
    body = False  # inside the BEGIN ... END of a trigger
    case = 0  # open CASE ... END pairs inside that body

    def end_word() -> None:
        nonlocal body, case
        if not word:
            return
        w = "".join(word).upper()
        word.clear()
        if w == "BEGIN" and not body and "TRIGGER" in words[:3] and words[:1] == ["CREATE"]:
            body = True
        elif body and w == "CASE":
            case += 1
        elif body and w == "END":
            if case:
                case -= 1
            else:
                body = False
        words.append(w)

    def end_statement() -> None:
        nonlocal space
        end_word()
        text = "".join(buf).strip()
        if text:
            out.add(text)
        buf.clear()
        words.clear()
        space = False

    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        if not (c.isalnum() or c == "_"):
            end_word()  # a `;` must see whether the word before it closed the trigger body
        if c in "'\"":
            j = i + 1
            while j < n:
                if sql[j] == c:
                    if j + 1 < n and sql[j + 1] == c:  # doubled quote: stays inside the string
                        j += 2
                        continue
                    break
                j += 1
            else:
                raise CannotParse(f"schema.sql has an unterminated {c} string near: {sql[i:i + 40]!r}")
            if space and buf:
                buf.append(" ")
            space = False
            buf.append(sql[i:j + 1])
            words.append("'")  # a quoted item is not a keyword
            i = j + 1
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j
            space = True
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            if j < 0:
                near = sql[i:i + 40]
                i = n  # never move back: even without the raise below the scan ends
                raise CannotParse(f"schema.sql has an unterminated /* comment near: {near!r}")
            else:
                i = j + 2
            space = True
        elif c == ";" and not body:
            end_statement()
            i += 1
        elif c.isspace():
            space = True
            i += 1
        else:
            if space and buf:
                buf.append(" ")
            space = False
            buf.append(c)
            if c.isalnum() or c == "_":
                word.append(c)
            i += 1
    end_word()
    if body:
        raise CannotParse("schema.sql has a CREATE TRIGGER with a BEGIN and no closing END")
    end_statement()
    return frozenset(out)


def parse(src: str) -> Schema:
    try:
        tree = ast.parse(src)
    except SyntaxError as e:
        raise CannotParse(f"db.py does not parse: {e}") from e
    version = None
    for node in tree.body:
        if (isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "SCHEMA_VERSION" for t in node.targets)
                and isinstance(node.value, ast.Constant) and isinstance(node.value.value, int)):
            version = node.value.value
    if version is None:
        raise CannotParse("cannot find a top-level `SCHEMA_VERSION = <int>`")
    out = Schema(version)
    comments = [(t.start[0], t.string) for t in tokenize.generate_tokens(io.StringIO(src).readline) if t.type == tokenize.COMMENT]
    for node in tree.body:
        if not (isinstance(node, ast.FunctionDef) and node.name in FUNCTIONS):
            continue
        doc = " ".join((ast.get_docstring(node) or "").split())
        sentences = [(int(m.group(1)), m.group(0)) for m in ENTRY_RE.finditer(doc)]
        out.entries.update(n for n, _ in sentences)
        labelled = [(line, int(m.group(1))) for line, text in comments
                    if node.lineno <= line <= (node.end_lineno or node.lineno) and (m := COMMENT_RE.match(text))]
        for place in ([n for n, _ in sentences], [n for _, n in labelled]):
            out.labels.update(place)
            out.repeated.update(n for n in place if place.count(n) > 1)
        if node.name == "_add_columns":
            for sub in ast.walk(node):
                if (isinstance(sub, ast.Tuple) and len(sub.elts) == 3
                        and all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in sub.elts)):
                    own = [n for line, n in labelled if line == sub.lineno]  # only a label on the row's own line
                    out.columns[f"{sub.elts[0].value}.{sub.elts[1].value}"] = own[0] if own else None  # type: ignore[attr-defined]
                    out.rows.add(tuple(e.value for e in sub.elts))  # type: ignore[attr-defined]
        else:
            for sub in ast.walk(node):
                if (isinstance(sub, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "wanted" for t in sub.targets)
                        and isinstance(sub.value, ast.Dict)):
                    try:
                        out.wanted = {k: tuple(v) for k, v in ast.literal_eval(sub.value).items()}
                    except (ValueError, TypeError) as e:
                        raise CannotParse(f"cannot read the `wanted` markers of _widen_checks: {e}") from e
    if not out.columns:
        raise CannotParse("`_add_columns` is missing or yields no (table, column, declaration) rows: "
                          "it was renamed or its row shape changed, so the check cannot see migrations")
    return out


def check(base_src: str, head_src: str, base_sql: str, head_sql: str) -> list[str]:
    """The problems of head against base, as messages. Empty means it passes."""
    base, head = parse(base_src), parse(head_src)
    base_stmts, head_stmts = statements(base_sql), statements(head_sql)
    for side, stmts in (("base", base_stmts), ("head", head_stmts)):
        if not stmts:
            raise CannotParse(f"schema.sql has no statements on the {side}: it is empty or only comments, "
                              "so the check cannot see schema changes")
    sql_changed = base_stmts != head_stmts
    widen_changed = base.wanted != head.wanted
    rows_changed = base.rows != head.rows
    errs: list[str] = []
    if head.version < base.version:
        errs.append(f"SCHEMA_VERSION is {head.version}, lower than the base's {base.version}.")
    for n in sorted(head.repeated):
        errs.append(f"v{n} is labelled more than once in one place. Each migration version appears once.")
    # A label is new when its value is new, when its docstring sentence count rises, or when it sits on a new column
    # row: two branches may both say v21 while main already has one. A reworded sentence is not new.
    new_columns = sorted(set(head.columns) - set(base.columns))
    new_labels = (head.labels - base.labels) | {n for n, c in head.entries.items() if c > base.entries[n]} \
        | {head.columns[c] for c in new_columns if head.columns[c] is not None}  # type: ignore[misc]
    for n in sorted(x for x in new_labels if x <= base.version):
        errs.append(f"v{n} is new on this branch but not above the base's SCHEMA_VERSION {base.version}. "
                    f"Existing databases at {base.version} never run it. Rebase and use {base.version + 1} or higher.")
    fresh = sorted(x for x in new_labels if x > base.version)
    changed = bool(new_labels or new_columns or sql_changed or widen_changed or rows_changed)
    if changed and head.version <= base.version:
        what = [f"v{x}" for x in fresh] + new_columns
        if rows_changed and not new_columns:
            what.append("_add_columns rows")
        if sql_changed:
            what.append("schema.sql")
        if widen_changed:
            what.append("_widen_checks markers")
        errs.append(f"schema changed but SCHEMA_VERSION was not raised (still {head.version}, the base's): "
                    + (f"{', '.join(what)}." if what else "an older migration label is new."))
    elif head.version > base.version and not changed:
        errs.append(f"SCHEMA_VERSION raised with no schema change (base {base.version}, head {head.version}): "
                    "no new label, column, schema.sql statement or _widen_checks marker. Revert the bump.")
    elif not fresh and head.version > base.version + 1:
        errs.append(f"SCHEMA_VERSION was raised from {base.version} to {head.version} with no new label. "
                    f"Without labels the bump must be exactly +1, to {base.version + 1}.")
    elif fresh:
        for n in range(base.version + 1, max(fresh) + 1):
            if n not in new_labels:
                errs.append(f"v{n} is missing: new labels {', '.join(f'v{x}' for x in fresh)} must be contiguous from v{base.version + 1}.")
        if max(fresh) > head.version:
            errs.append(f"v{max(fresh)} is labelled but SCHEMA_VERSION is only {head.version}.")
        elif max(fresh) < head.version:
            for n in range(max(fresh) + 1, head.version + 1):
                errs.append(f"v{n} is missing: SCHEMA_VERSION is {head.version} but the newest label is v{max(fresh)}.")
    return errs


def git_show(repo: Path, ref: str, path: str) -> str:
    r = subprocess.run(["git", "show", f"{ref}:{path}"], cwd=repo, capture_output=True, text=True)
    if r.returncode != 0:
        raise CannotParse(f"cannot read {path} at {ref}: {r.stderr.strip()}")
    return r.stdout


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--base", default="origin/main", help="the PR base ref (default origin/main)")
    ap.add_argument("--head", help="read the head from this ref instead of the working tree")
    ap.add_argument("--repo", default=".", help="the git repository (default .)")
    ap.add_argument("--path", default="src/moshpit/db.py")
    ap.add_argument("--schema-path", default="src/moshpit/schema.sql")
    a = ap.parse_args(argv)
    repo = Path(a.repo)
    try:
        def head_file(p: str) -> str:
            return git_show(repo, a.head, p) if a.head else (repo / p).read_text()

        errs = check(git_show(repo, a.base, a.path), head_file(a.path),
                     git_show(repo, a.base, a.schema_path), head_file(a.schema_path))
    except (CannotParse, OSError) as e:
        print(f"check_schema_versions: {e}", file=sys.stderr)
        return 2
    if errs:
        print(f"Schema versions do not follow merge order (base {a.base}):")
        for e in errs:
            print(f"- {e}")
        return 1
    print(f"Schema versions ok against {a.base}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
