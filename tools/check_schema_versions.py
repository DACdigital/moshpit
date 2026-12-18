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
- SCHEMA_VERSION is raised when a migration or column is new.
It passes when nothing schema-related changed. Old labels have gaps (there is no v1, v6, v13 label), so the old
history is not required to be contiguous: only the new part is.
Head defaults to the file in the working tree. Exit 0: ok. Exit 1: problems. Exit 2: the tool could not run.
"""

import argparse
import ast
import io
import re
import subprocess
import sys
import tokenize
from dataclasses import dataclass, field
from pathlib import Path

FUNCTIONS = ("_add_columns", "_widen_checks")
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
    entries: set[tuple[int, str]] = field(default_factory=set)  # docstring sentences "vN adds ..."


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
        out.entries.update(sentences)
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
    return out


def check(base_src: str, head_src: str) -> list[str]:
    """The problems of head against base, as messages. Empty means it passes."""
    base, head = parse(base_src), parse(head_src)
    errs: list[str] = []
    if head.version < base.version:
        errs.append(f"SCHEMA_VERSION is {head.version}, lower than the base's {base.version}.")
    for n in sorted(head.repeated):
        errs.append(f"v{n} is labelled more than once in one place. Each migration version appears once.")
    # A label is new when its value is new, or it sits on a new docstring sentence or a new column row:
    # two branches may both say v21 while main already has one.
    new_columns = sorted(set(head.columns) - set(base.columns))
    new_labels = (head.labels - base.labels) | {n for n, _ in head.entries - base.entries} \
        | {head.columns[c] for c in new_columns if head.columns[c] is not None}  # type: ignore[misc]
    for n in sorted(x for x in new_labels if x <= base.version):
        errs.append(f"v{n} is new on this branch but not above the base's SCHEMA_VERSION {base.version}. "
                    f"Existing databases at {base.version} never run it. Rebase and use {base.version + 1} or higher.")
    fresh = sorted(x for x in new_labels if x > base.version)
    if (fresh or new_columns or any(x <= base.version for x in new_labels)) and head.version <= base.version:
        what = [f"v{x}" for x in fresh] + new_columns
        errs.append(f"SCHEMA_VERSION was not raised (still {head.version}, the base's) but a migration or column is new"
                    + (f": {', '.join(what)}." if what else "."))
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
    a = ap.parse_args(argv)
    repo = Path(a.repo)
    try:
        base_src = git_show(repo, a.base, a.path)
        head_src = git_show(repo, a.head, a.path) if a.head else (repo / a.path).read_text()
        errs = check(base_src, head_src)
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
