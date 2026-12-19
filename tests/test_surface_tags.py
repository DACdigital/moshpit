"""surface_tags: a diff is `security` unless every changed path is allowlisted; keyword tags are hints only.

Every case runs through a real tiny git repo, so paths, renames, modes and quoting reach the tool exactly as git
prints them.
"""

import os
import subprocess
from pathlib import Path

import pytest

from tools import surface_tags

TEST_A = "def test_a():\n    assert 1\n"


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       capture_output=True, text=True, check=True)
    return r.stdout


def _commit(repo: Path, msg: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", msg)
    return _git(repo, "rev-parse", "HEAD").strip()


def _put(repo: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


def run_case(tmp_path: Path, base=None, write=None, delete=(), mv=(), chmod=()) -> list[str]:
    """Commit `base`, then apply write/delete/mv/chmod and commit again; the tags of that second commit."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _put(repo, base or {})
    first = _commit(repo, "base")
    for old, new in mv:
        (repo / new).parent.mkdir(parents=True, exist_ok=True)
        _git(repo, "mv", old, new)
    for rel in delete:
        (repo / rel).unlink()
    _put(repo, write or {})
    for rel in chmod:
        (repo / rel).chmod(0o755)
    second = _commit(repo, "head")
    return surface_tags.tags_of(first, second, repo)


SEC = ["security"]
DOC = {"docs/x.md": "# x\n"}


@pytest.mark.parametrize("kw", [
    # allowlisted: docs and *.md, but never under a .claude dir; scripts, hooks and CI are never allowlisted
    dict(write={"docs/x.md": "# new\n"}),
    dict(base=DOC, write={"docs/x.md": "# changed\n"}),
    dict(base={"docs/img.txt": "a\n"}, write={"docs/img.txt": "b\n"}),
    dict(base={"README.md": "a\n"}, write={"README.md": "b\n"}),
    dict(write={"src/notes.md": "a\n"}, expected=SEC),
    dict(write={".claude/skills/x.md": "a\n"}, expected=SEC),
    dict(write={".claude/settings.json": "{}\n"}, expected=SEC),
    dict(write={"pkg/.claude/x.md": "a\n"}, expected=SEC),
    dict(write={"docs/.claude/x.md": "a\n"}, expected=SEC),
    dict(write={".github/README.md": "a\n"}, expected=SEC),
    dict(write={".github/workflows/ci.yml": "on: push\n"}, expected=SEC),
    dict(write={"AGENTS.md": "a\n"}, expected=SEC),
    dict(write={"CLAUDE.md": "a\n"}, expected=SEC),
    dict(write={"GEMINI.md": "a\n"}, expected=SEC),
    dict(write={"pkg/sub/CLAUDE.md": "a\n"}, expected=SEC),
    dict(write={"docs/AGENTS.md": "a\n"}, expected=SEC),
    dict(base={"README.md": "# x\n"}, mv=[("README.md", "CLAUDE.md")], expected=SEC),
    dict(base={"CLAUDE.md": "# x\n"}, mv=[("CLAUDE.md", "README.md")], expected=SEC),
    dict(base={"AGENTS.md": "a\n"}, delete=["AGENTS.md"], expected=SEC),
    dict(write={"scripts/notes.md": "a\n"}, expected=SEC),
    dict(write={"scripts/run.sh": "echo hi\n"}, expected=SEC),
    dict(write={".githooks/README.md": "a\n"}, expected=SEC),
    dict(write={".githooks/pre-push": "exit 0\n"}, expected=SEC),
    dict(write={"docs/hooks/pre-commit": "exit 0\n"}, expected=SEC),
    # docs/** takes any file type on purpose
    dict(write={"docs/x.sh": "echo hi\n"}),
    # never-dirs match in any letter case, on every path part, old and new path
    dict(write={".Claude/skills/x.md": "a\n"}, expected=SEC),
    dict(write={".GitHub/x.md": "a\n"}, expected=SEC),
    dict(write={"Scripts/x.md": "a\n"}, expected=SEC),
    dict(write={"pkg/.CLAUDE/x.md": "a\n"}, expected=SEC),
    dict(base={"docs/a.md": "a\n"}, mv=[("docs/a.md", ".Claude/a.md")], expected=SEC),
    # a path with any dot-led component is never allowlisted (agent and editor config dirs), old and new path
    dict(write={".cursor/rules/x.md": "a\n"}, expected=SEC),
    dict(write={".gemini/x.md": "a\n"}, expected=SEC),
    dict(write={".codex/x.md": "a\n"}, expected=SEC),
    dict(write={".windsurf/x.md": "a\n"}, expected=SEC),
    dict(write={".vscode/settings.json": "{}\n"}, expected=SEC),
    dict(write={"docs/.hidden/a.md": "a\n"}, expected=SEC),
    dict(write={".Cursor/x.md": "a\n"}, expected=SEC),
    dict(base={"docs/a.md": "a\n"}, mv=[("docs/a.md", ".cursor/a.md")], expected=SEC),
    # agent instruction file names, at any depth and in any letter case
    dict(write={"docs/copilot-instructions.md": "a\n"}, expected=SEC),
    dict(write={".github/copilot-instructions.md": "a\n"}, expected=SEC),
    dict(write={"pkg/.cursorrules": "a\n"}, expected=SEC),
    dict(write={"Copilot-Instructions.md": "a\n"}, expected=SEC),
    # ui: style files only
    dict(base={"ui/a.css": "a{}\n"}, write={"ui/a.css": "b{}\n"}, expected=["UI"]),
    dict(write={"ui/src/a.scss": "b{}\n"}, expected=["UI"]),
    dict(write={"ui/a.tsx": "export const a = 1\n"}, expected=["security", "UI"]),
    dict(write={"ui/a.svg": "<svg/>\n"}, expected=["security", "UI"]),
    dict(write={"src/app.py": "x = 1\n"}, expected=SEC),
    dict(write={"a.css": "a{}\n"}, expected=["security", "UI"]),
    # removed and renamed files are judged on the old and the new path
    dict(base=DOC, delete=["docs/x.md"]),
    dict(base={"src/app.py": "x = 1\n"}, delete=["src/app.py"], expected=SEC),
    dict(base={".githooks/pre-push": "exit 0\n"}, delete=[".githooks/pre-push"], expected=SEC),
    dict(base={".claude/x.md": "a\n"}, delete=[".claude/x.md"], expected=SEC),
    dict(base={"docs/x.md": "# x\n"}, mv=[("docs/x.md", "docs/y.md")]),
    dict(base={"docs/x.md": "# x\n"}, mv=[("docs/x.md", "src/x.py")], expected=SEC),
    dict(base={"src/x.py": "# x\n"}, mv=[("src/x.py", "docs/x.md")], expected=SEC),
    dict(base={"docs/x.md": "# x\n"}, mv=[("docs/x.md", ".claude/x.md")], expected=SEC),
    dict(base={".claude/x.md": "# x\n"}, mv=[(".claude/x.md", "docs/x.md")], expected=SEC),
    # tests: only a new test file counts; any change to an existing test, or its removal, is security
    dict(write={"tests/test_new.py": TEST_A}),
    dict(write={"tests/sub/test_new.py": TEST_A}),
    dict(write={"tests/test_new.py": TEST_A, "docs/x.md": "# x\n"}),
    dict(base={"tests/test_a.py": TEST_A}, write={"tests/test_a.py": TEST_A.replace("1", "2")}, expected=SEC),
    dict(base={"tests/test_a.py": TEST_A}, write={"tests/test_a.py": TEST_A + "\ndef test_b():\n    pass\n"},
         expected=SEC),
    dict(base={"tests/test_a.py": TEST_A}, delete=["tests/test_a.py"], expected=SEC),
    dict(base={"tests/test_a.py": TEST_A + "x = 1\n"}, write={"tests/test_a.py": TEST_A}, expected=SEC),
    dict(base={"tests/test_a.py": TEST_A}, mv=[("tests/test_a.py", "tests/test_b.py")], expected=SEC),
    dict(base={"tests/test_a.py": TEST_A}, write={"tests/test_new.py": TEST_A, "tests/test_a.py": "x = 1\n"},
         expected=SEC),
    dict(write={"tests/conftest.py": "import os\n"}, expected=SEC),
    dict(write={"tests/data.json": "{}\n"}, expected=SEC),
    # a data part anywhere under tests/, in any letter case, is fixture territory: never allowlisted
    dict(write={"tests/data/test_x.py": TEST_A}, expected=SEC),
    dict(write={"tests/fixtures/data/test_x.py": TEST_A}, expected=SEC),
    dict(write={"tests/Data/test_x.py": TEST_A}, expected=SEC),
    dict(write={"tests/test_new.py": TEST_A, "src/app.py": "x = 1\n"}, expected=SEC),
    # paths git would quote (non-ASCII, tab): read raw, never as a quoted string
    dict(write={"docs/zażółć.md": "a\n"}),
    dict(write={"src/zażółć.py": "a\n"}, expected=SEC),
    dict(write={".claude/skills/zażółć.md": "a\n"}, expected=SEC),
    dict(write={"docs/a\tb.md": "a\n"}),
    dict(write={"src/a\tb.py": "a\n"}, expected=SEC),
    dict(base={"docs/zażółć.md": "a\n"}, mv=[("docs/zażółć.md", "src/żółć.py")], expected=SEC),
    dict(write={"docs/a b.md": "a\n"}),
    # a mode change, or a new mode other than 100644, is security unless the path is under docs/
    dict(base={"ui/a.css": "a{}\n"}, chmod=["ui/a.css"], expected=["security", "UI"]),
    dict(base={"README.md": "a\n"}, chmod=["README.md"], expected=SEC),
    dict(write={"tests/test_x.py": TEST_A}, chmod=["tests/test_x.py"], expected=SEC),
    dict(base={"docs/a.sh": "echo hi\n"}, chmod=["docs/a.sh"]),
    dict(base=DOC, chmod=["docs/x.md"]),
    dict(base={"src/app.py": "x = 1\n"}, chmod=["src/app.py"], expected=SEC),
    dict(write={"src/run.sh": "echo hi\n"}, chmod=["src/run.sh"], expected=SEC),
    dict(write={"docs/x.sh": "echo hi\n"}, chmod=["docs/x.sh"]),
    # *.md is allowed only under a top-level docs/ and as the four root files; the match is exact
    dict(write={"CHANGELOG.md": "a\n"}),
    dict(write={"CONTRIBUTING.md": "a\n"}),
    dict(write={"LICENSE.md": "a\n"}),
    dict(write={"pkg/README.md": "a\n"}, expected=SEC),
    dict(write={"src/x.md": "a\n"}, expected=SEC),
    dict(write={"CLAUDE.local.md": "a\n"}, expected=SEC),
    dict(write={"AGENTS.override.md": "a\n"}, expected=SEC),
    dict(write={"AGENT.md": "a\n"}, expected=SEC),
    dict(write={"QWEN.md": "a\n"}, expected=SEC),
    dict(write={"CONVENTIONS.md": "a\n"}, expected=SEC),
    dict(write={"a/b/docs/x.md": "a\n"}, expected=SEC),
    dict(write={"DOCS/x.md": "a\n"}, expected=SEC),
    dict(write={"readme.md": "a\n"}, expected=SEC),
    # a data part under tests/ beats the *.md and docs rules
    dict(write={"tests/data/x.md": "a\n"}, expected=SEC),
    dict(write={"tests/Data/x.md": "a\n"}, expected=SEC),
    dict(write={"tests/fixtures/data/x.md": "a\n"}, expected=SEC),
    # an empty diff touches nothing
    dict(),
])
def test_the_allowlist(tmp_path, kw):
    kw = dict(kw)
    expected = kw.pop("expected", [])
    assert run_case(tmp_path, **kw) == expected


def test_a_new_symlink_is_never_allowlisted(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    first = _commit(repo, "base")
    (repo / "docs").mkdir()
    os.symlink("/etc/hostname", repo / "docs" / "x.md")
    second = _commit(repo, "head")
    assert surface_tags.tags_of(first, second, repo) == SEC


# keyword tags are hints: they print whatever the allowlist says. The file is docs/x.md, so only hints show.
def test_a_bumped_submodule_is_security_even_when_git_is_told_to_ignore_it(tmp_path):
    sub = tmp_path / "sub"
    sub.mkdir()
    _git(sub, "init", "-q", "-b", "main")
    (sub / "a.txt").write_text("1\n")
    _commit(sub, "one")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "mod")
    _git(repo, "config", "submodule.mod.ignore", "all")
    first = _commit(repo, "base")
    (sub / "a.txt").write_text("2\n")
    _commit(sub, "two")
    _git(repo / "mod", "-c", "protocol.file.allow=always", "pull", "-q")
    _git(repo, "add", "mod")
    second = _commit(repo, "bump")
    assert surface_tags.tags_of(first, second, repo) == SEC


ALLOW_SHAPES = ["docs/x.md", "docs/x.sh", "README.md", "ui/a.css", "tests/test_x.py"]
_PLAIN = ("100644", "100644")
_NEW = ("000000", "100644")


def _deny_paths(shape: str) -> list[str]:
    """Every deny rule applied to one allow shape: the rule's feature put into the shape's path, in several letter
    cases and at several depths."""
    parts = shape.split("/")
    dirs, name = parts[:-1], parts[-1]
    out = []
    for d in (".claude", ".hidden", ".cursor", ".github", "scripts", "hooks"):
        for variant in (d, d.upper(), d.title()):
            for i in range(len(dirs) + 1):  # the dir at every position among the shape's own dirs
                out.append("/".join(dirs[:i] + [variant] + dirs[i:] + [name]))
    out.append("/".join(dirs + ["." + name]))  # a dot-led file name
    for agent in ("AGENTS.md", "CLAUDE.md", "GEMINI.md", "copilot-instructions.md", ".cursorrules"):
        for variant in (agent, agent.upper(), agent.lower(), agent.title()):
            out.append("/".join(dirs + [variant]))
    for variant in ("conftest.py", "Conftest.py", "CONFTEST.PY"):
        out.append("/".join(dirs + [variant]))
    for data in ("data", "Data", "DATA"):  # a data part under tests/, whatever the shape
        out += [f"tests/{data}/{name}", f"tests/{data}/sub/{name}", f"tests/sub/{data}/{name}"]
        if dirs[:1] == ["tests"]:
            out.append("/".join(["tests", data] + dirs[1:] + [name]))
    return out + ["a/b/" + p for p in out]  # the same, one level deeper


def _deny_changes(shape: str) -> list[tuple[str, surface_tags.Change]]:
    """Every deny rule on the change itself (type and mode), applied to one allow shape."""
    ch = surface_tags.Change
    out = [
        ("symlink", ch("A", [shape], ("000000", "120000"))),
        ("symlink edit", ch("M", [shape], ("120000", "120000"))),
        ("submodule", ch("A", [shape], ("000000", "160000"))),
        ("submodule bump", ch("M", [shape], ("160000", "160000"))),
        ("type change", ch("T", [shape], ("100644", "100755"))),
        ("type change to symlink", ch("T", [shape], ("100644", "120000"))),
    ]
    if shape.split("/")[0] != "docs":  # inside docs/ a plain mode change is allowed
        out += [
            ("chmod +x", ch("M", [shape], ("100644", "100755"))),
            ("chmod -x", ch("M", [shape], ("100755", "100644"))),
            ("new executable", ch("A", [shape], ("000000", "100755"))),
        ]
    return out


def test_no_deny_rule_is_beaten_by_an_allow_shape():
    """One property: every deny rule x every allow shape is `security`. Each allow shape alone is allowed, so a
    failure here is a deny rule that an allow branch returns ahead of. Deny rules judge the old and the new path."""
    ch = surface_tags.Change
    for shape in ALLOW_SHAPES:  # the controls: the shapes themselves pass
        assert "security" not in surface_tags.tags_in([ch("A", [shape], _NEW)], []), shape
    missed = []
    for shape in ALLOW_SHAPES:
        for path in _deny_paths(shape):
            for c in (ch("A", [path], _NEW), ch("R", [path, shape], _PLAIN), ch("R", [shape, path], _PLAIN),
                      ch("D", [path], ("100644", "000000"))):
                if "security" not in surface_tags.tags_in([c], []):
                    missed.append(c)
            # one denied path among allowed ones still taints the whole diff
            if "security" not in surface_tags.tags_in([ch("A", [shape], _NEW), ch("A", [path], _NEW)], []):
                missed.append(path)
        for label, c in _deny_changes(shape):
            if "security" not in surface_tags.tags_in([c], []):
                missed.append((label, c))
    assert not missed, f"{len(missed)} allowed, first: {missed[:5]}"


@pytest.mark.parametrize("line,tags", [
    ("handle = subprocess.Popen(['ls', '-la'])", ["subprocess"]),
    ("text = Path('notes.txt').read_text()", ["files"]),
    ("run(['git', 'push', 'origin', 'main'])", ["git"]),
    ("os.system('make all')", ["shell"]),
    ("r = requests.get('https://example.invalid/x')", ["HTTP"]),
    ("password = os.environ['DB_PASSWORD']", ["secrets"]),
    ("CREATE TABLE item (id INTEGER)", ["migrations"]),
    ("async def go():", ["concurrency"]),
    ("document.getElementById('x')", ["UI"]),
    ("out = check_output(['git', 'rev-parse', 'HEAD'])", ["subprocess", "git"]),
    ("subprocess.run('ls -la', shell=True)", ["subprocess", "shell"]),
    ("nothing of interest", []),
])
def test_keyword_hints(tmp_path, line, tags):
    assert run_case(tmp_path, base=DOC, write={"docs/x.md": f"# x\n{line}\n"}) == tags


@pytest.mark.parametrize("name,kw,expected", [
    # the first tag is `security`, then the hints in table order
    ("hints after security", dict(write={"src/app.py": "subprocess.run(['ls'])\n"}), ["security", "subprocess"]),
    # an added line that starts with `++` is an added line, not a header
    ("a ++ line in code", dict(base={"src/app.py": "x = 1\n"}, write={"src/app.py": "x = 1\n++ subprocess.run(1)\n"}),
     ["security", "subprocess"]),
    ("a ++ line in docs", dict(base=DOC, write={"docs/x.md": "# x\n++ subprocess.run(1)\n"}), ["subprocess"]),
    # a header-looking added line is text, never a path
    ("a header-looking line", dict(base=DOC, write={"docs/x.md": "# x\n++ b/src/app.py\n+++ b/src/app.py\n"}), []),
    ("a diff-looking line", dict(base=DOC, write={"docs/x.md": "# x\ndiff --git a/src/a.py b/src/a.py\n"}), []),
    # removed lines never hint
    ("a removed line", dict(base={"src/app.py": "import subprocess\n"}, write={"src/app.py": "import os\n"}),
     ["security"]),
    ("a removed -- line", dict(base={"docs/x.md": "-- subprocess.run\nkeep\n"}, write={"docs/x.md": "keep\n"}), []),
    # a path pattern hints on the old and the new path of a rename
    ("a hint from a path", dict(write={"docs/migrations/0001.sql": "-- a\n"}), ["migrations"]),
    ("a hint from a renamed path",
     dict(base={"docs/migrations/0001.sql": "-- a\n"}, mv=[("docs/migrations/0001.sql", "docs/x.md")]),
     ["migrations"]),
    ("a CR in an added line", dict(base=DOC, write={"docs/x.md": "# x\nok\rsubprocess.run(1)\n"}), ["subprocess"]),
])
def test_order_and_line_parsing(tmp_path, name, kw, expected):
    assert run_case(tmp_path, **kw) == expected


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A tiny repo: one quiet commit, then one that adds a subprocess call in src."""
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    (r / "a.py").write_text("x = 1\n")
    _commit(r, "base")
    (r / "b.py").write_text("import subprocess\nsubprocess.run(['ls'])\n")
    _commit(r, "head")
    return r


def test_the_git_call_reads_two_revisions(repo):
    base = _git(repo, "rev-parse", "HEAD~1").strip()
    assert surface_tags.tags_of(base, "HEAD", repo) == ["security", "subprocess"]


def test_main_prints_one_tag_per_line(repo, capsys):
    base = _git(repo, "rev-parse", "HEAD~1").strip()
    assert surface_tags.main([base, "HEAD", "--repo", str(repo)]) == 0
    assert capsys.readouterr().out.split() == ["security", "subprocess"]


def test_main_reports_a_revision_it_cannot_read(tmp_path, capsys):
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    assert surface_tags.main(["no-such-rev", "HEAD", "--repo", str(r)]) == 2
    assert "surface_tags" in capsys.readouterr().err
