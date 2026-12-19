"""tools/select_tests.py: which test files a branch should run. Fake content in a tmp git repo."""

import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

from tools import select_tests as st

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]


def git(repo: Path, *args: str) -> None:
    subprocess.run([*GIT, *args], cwd=repo, check=True, capture_output=True)


def write(repo: Path, rel: str, text: str) -> None:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    write(tmp_path, "src/moshpit/__init__.py", "")
    write(tmp_path, "src/moshpit/alpha.py", "A = 1\n")
    write(tmp_path, "src/moshpit/sub/__init__.py", "")
    write(tmp_path, "src/moshpit/sub/beta.py", "B = 1\n")
    write(tmp_path, "src/moshpit/gamma.py", "G = 1\n")
    write(tmp_path, "tools/helper.py", "H = 1\n")
    write(tmp_path, "tests/__init__.py", "")
    write(tmp_path, "tests/conftest.py", "")
    write(tmp_path, "tests/fakes.py", "F = 1\n")
    write(tmp_path, "tests/test_uses_alpha.py", "import moshpit.alpha\n")
    write(tmp_path, "tests/test_uses_beta.py", "from moshpit.sub import beta\n")
    write(tmp_path, "tests/test_uses_beta_multi.py", "from moshpit.sub import (\n    other,\n    beta,\n)\n")
    write(tmp_path, "tests/test_patches_beta.py", 'p = "moshpit.sub.beta.B"\n')
    write(tmp_path, "tests/test_uses_top.py", "from moshpit import gamma\n")
    write(tmp_path, "tests/test_uses_helper.py", "from tools import helper\n")
    write(tmp_path, "tests/test_uses_fakes.py", "from tests.fakes import F\n")
    write(tmp_path, "tests/test_alphabet.py", "X = 1\n")  # bare prefix of the stem alpha, imports nothing
    write(tmp_path, "tests/test_unrelated.py", "import moshpit.alphanumeric\n")
    write(tmp_path, "docs/readme.md", "x\n")
    write(tmp_path, "src/moshpit/schema.sql", "create table t (a int);\n")
    write(tmp_path, "src/moshpit/template/prompt.md", "prompt\n")
    write(tmp_path, "scripts/run.sh", "echo run\n")
    write(tmp_path, "scripts/lonely.sh", "echo lonely\n")
    write(tmp_path, "ui/app.tsx", "export {}\n")
    write(tmp_path, "tests/test_uses_sql.py", 'SQL = "schema.sql"\n')
    write(tmp_path, "tests/test_uses_template.py", 'T = "template/prompt.md"\n')
    write(tmp_path, "tests/test_uses_script.py", 'S = "scripts/run.sh"\n')
    # the lookbehind: a longer or dotted prefix before "moshpit.gamma" is not an import of it
    write(tmp_path, "tests/test_lookbehind.py", "import notmoshpit.gamma\nimport other.moshpit.gamma\n")
    # a one-level import chain for the transitive-selection test: chain_b imports chain_a, chain_c imports chain_b
    write(tmp_path, "src/moshpit/chain_a.py", "A = 1\n")
    write(tmp_path, "src/moshpit/chain_b.py", "from moshpit import chain_a\n")
    write(tmp_path, "src/moshpit/chain_c.py", "from moshpit import chain_b\n")
    write(tmp_path, "tests/test_chain_a.py", "from moshpit import chain_a\n")
    write(tmp_path, "tests/test_chain_b.py", "from moshpit import chain_b\n")
    write(tmp_path, "tests/test_chain_c.py", "from moshpit import chain_c\n")
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "base")
    git(tmp_path, "checkout", "-q", "-b", "work")
    return tmp_path


def commit_change(repo: Path, rel: str, text: str = "changed = 1\n") -> None:
    write(repo, rel, text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "change")


def selected(repo: Path, base: str = "main") -> list[str]:
    return st.select(repo, st.changed_files(repo, base, "HEAD"))


def test_a_changed_src_module_selects_the_tests_that_import_it(repo: Path) -> None:
    commit_change(repo, "src/moshpit/alpha.py")
    assert selected(repo) == ["tests/test_uses_alpha.py"]


def test_from_package_import_module_dotted_string_and_multiline_import_all_count(repo: Path) -> None:
    commit_change(repo, "src/moshpit/sub/beta.py")
    assert selected(repo) == [
        "tests/test_patches_beta.py",
        "tests/test_uses_beta.py",
        "tests/test_uses_beta_multi.py",
    ]


def test_a_top_level_module_is_found_through_from_moshpit_import(repo: Path) -> None:
    commit_change(repo, "src/moshpit/gamma.py")
    assert selected(repo) == ["tests/test_uses_top.py"]


def test_a_changed_test_file_selects_itself_only(repo: Path) -> None:
    commit_change(repo, "tests/test_unrelated.py")
    assert selected(repo) == ["tests/test_unrelated.py"]


def test_a_deleted_test_file_selects_nothing(repo: Path) -> None:
    git(repo, "rm", "-q", "tests/test_unrelated.py")
    git(repo, "commit", "-q", "-m", "rm")
    assert selected(repo) == []


def test_a_docs_only_change_selects_none(repo: Path) -> None:
    commit_change(repo, "docs/readme.md", "y\n")
    assert selected(repo) == []


def test_a_conftest_change_selects_none(repo: Path) -> None:
    commit_change(repo, "tests/conftest.py", "# c\n")
    assert selected(repo) == []


def test_a_changed_tools_module_and_a_changed_test_helper_select_their_importers(repo: Path) -> None:
    commit_change(repo, "tools/helper.py")
    commit_change(repo, "tests/fakes.py")
    assert selected(repo) == ["tests/test_uses_fakes.py", "tests/test_uses_helper.py"]


def test_a_module_name_that_only_starts_the_same_is_not_an_import(repo: Path) -> None:
    commit_change(repo, "src/moshpit/alpha.py")
    assert "tests/test_unrelated.py" not in selected(repo)


def test_the_base_can_be_overridden(repo: Path) -> None:
    commit_change(repo, "src/moshpit/alpha.py")
    git(repo, "branch", "mid")
    commit_change(repo, "src/moshpit/gamma.py")
    assert selected(repo, "mid") == ["tests/test_uses_top.py"]
    assert "tests/test_uses_alpha.py" in selected(repo, "main")


def test_main_prints_the_list_and_a_bad_base_exits_2(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    commit_change(repo, "src/moshpit/gamma.py")
    argv = ["select_tests", "--repo", str(repo), "--base", "main"]
    with mock.patch.object(sys, "argv", argv):
        assert st.main() == 0
    assert capsys.readouterr().out == "tests/test_uses_top.py\n"
    with mock.patch.object(sys, "argv", [*argv[:-1], "no-such-ref"]):
        assert st.main() == 2


def _rename_alpha(repo: Path) -> None:
    git(repo, "mv", "src/moshpit/alpha.py", "src/moshpit/alpha2.py")
    git(repo, "commit", "-q", "-m", "rename")


def _delete_gamma(repo: Path) -> None:
    git(repo, "rm", "-q", "src/moshpit/gamma.py")
    git(repo, "commit", "-q", "-m", "rm")


def _dirty(repo: Path) -> None:
    write(repo, "src/moshpit/alpha.py", "A = 2\n")  # tracked, not committed
    write(repo, "tests/test_brand_new.py", "def test_x():\n    pass\n")  # untracked


# Every changed file ends up mapped to tests or listed as unmapped: nothing is silently dropped.
# (id, change, selected tests, unmapped files, dirty files)
CASES = [
    ("rename: tests of the old name run, the new name has none",
     _rename_alpha, ["tests/test_uses_alpha.py"], ["src/moshpit/alpha2.py"], []),
    ("deleted module: its importers run", _delete_gamma, ["tests/test_uses_top.py"], [], []),
    ("sql file: found by name in tests", lambda r: commit_change(r, "src/moshpit/schema.sql"),
     ["tests/test_uses_sql.py"], [], []),
    ("md template: found by name in tests", lambda r: commit_change(r, "src/moshpit/template/prompt.md"),
     ["tests/test_uses_template.py"], [], []),
    ("script with a test that names it", lambda r: commit_change(r, "scripts/run.sh"),
     ["tests/test_uses_script.py"], [], []),
    ("script no test names", lambda r: commit_change(r, "scripts/lonely.sh"), [], ["scripts/lonely.sh"], []),
    ("ui file", lambda r: commit_change(r, "ui/app.tsx"), [], ["ui/app.tsx"], []),
    ("conftest and the lock have no direct test", lambda r: commit_change(r, "tests/conftest.py", "# c\n"),
     [], ["tests/conftest.py"], []),
    ("docs only is not code", lambda r: commit_change(r, "docs/readme.md", "y\n"), [], [], []),
    ("dirty and untracked files are included and named", _dirty,
     ["tests/test_brand_new.py", "tests/test_uses_alpha.py"], [],
     ["src/moshpit/alpha.py", "tests/test_brand_new.py"]),
    ("lookbehind: a prefixed name is not an import", lambda r: commit_change(r, "src/moshpit/gamma.py"),
     ["tests/test_uses_top.py"], [], []),
]


@pytest.mark.parametrize("change,selected_tests,unmapped,dirty", [c[1:] for c in CASES], ids=[c[0] for c in CASES])
def test_every_changed_file_is_mapped_to_tests_or_listed_as_unmapped(
    repo: Path, change, selected_tests: list[str], unmapped: list[str], dirty: list[str]
) -> None:
    change(repo)
    plan = st.plan(repo, "main", "HEAD")
    assert plan.selected == selected_tests
    assert plan.unmapped == unmapped
    assert plan.dirty == dirty


def test_main_prints_unmapped_and_dirty_files_on_their_own_lines(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    commit_change(repo, "ui/app.tsx")
    write(repo, "tests/test_brand_new.py", "def test_x():\n    pass\n")
    with mock.patch.object(sys, "argv", ["select_tests", "--repo", str(repo), "--base", "main"]):
        assert st.main() == 0
    assert capsys.readouterr().out.splitlines() == [
        "tests/test_brand_new.py", "unmapped: ui/app.tsx", "dirty: tests/test_brand_new.py"
    ]


def _change_chain_a(repo: Path) -> None:
    commit_change(repo, "src/moshpit/chain_a.py")


def _change_chain_b(repo: Path) -> None:
    commit_change(repo, "src/moshpit/chain_b.py")


def _change_chain_c(repo: Path) -> None:
    commit_change(repo, "src/moshpit/chain_c.py")


def _delete_chain_a(repo: Path) -> None:
    git(repo, "rm", "-q", "src/moshpit/chain_a.py")
    git(repo, "commit", "-q", "-m", "rm")


# Transitive selection, one level: when a module changes, the tests of its direct importers are also selected.
# The importer of an importer is NOT selected (chain_c is left to CI). chain_b imports chain_a, chain_c imports chain_b.
# (id, change, selected tests)
TRANSITIVE = [
    ("base changed: its own test and the importer's test; the importer-of-an-importer's test is not picked",
     _change_chain_a, ["tests/test_chain_a.py", "tests/test_chain_b.py"]),
    ("middle changed: its own test and its importer's test",
     _change_chain_b, ["tests/test_chain_b.py", "tests/test_chain_c.py"]),
    ("top changed (an importer of an importer): only its own test",
     _change_chain_c, ["tests/test_chain_c.py"]),
    ("deleted base: the tests importing it and its importer's test",
     _delete_chain_a, ["tests/test_chain_a.py", "tests/test_chain_b.py"]),
    ("non-python file: matched by name, no transitive step",
     lambda r: commit_change(r, "src/moshpit/schema.sql"), ["tests/test_uses_sql.py"]),
]


@pytest.mark.parametrize("change,selected_tests", [c[1:] for c in TRANSITIVE], ids=[c[0] for c in TRANSITIVE])
def test_a_changed_module_also_selects_the_tests_of_its_importers_one_level_deep(
    repo: Path, change, selected_tests: list[str]
) -> None:
    change(repo)
    assert selected(repo) == selected_tests


# Name-boundary matching: a changed module's stem selects test_<stem>.py exactly, or test_<stem>_*.py on
# the underscore boundary. A bare prefix is not a match: a changed alpha.py must not select test_alphabet.py.
# Each row builds its own tiny repo (selection needs no git): (id, files, changed, expected selection)
BOUNDARY = [
    ("the exact name test_<stem>.py is selected",
     [("src/moshpit/alpha.py", "A = 1\n"), ("tests/test_alpha.py", "A = 1\n")],
     ["src/moshpit/alpha.py"], ["tests/test_alpha.py"]),
    ("the underscore boundary test_<stem>_*.py is selected",
     [("src/moshpit/alpha.py", "A = 1\n"), ("tests/test_alpha_x.py", "A = 1\n")],
     ["src/moshpit/alpha.py"], ["tests/test_alpha_x.py"]),
    ("a bare prefix test_alphabet.py is not selected",
     [("src/moshpit/alpha.py", "A = 1\n"), ("tests/test_alphabet.py", "X = 1\n")],
     ["src/moshpit/alpha.py"], []),
    ("the same through the one-level importer step",
     [("src/moshpit/alpha.py", "A = 1\n"),
      ("src/moshpit/alpha_imp.py", "from moshpit import alpha\n"),
      ("tests/test_of_alpha_imp.py", "from moshpit import alpha_imp\n"),
      ("tests/test_alphabet.py", "X = 1\n")],
     ["src/moshpit/alpha.py"], ["tests/test_of_alpha_imp.py"]),
]


@pytest.mark.parametrize("files,changed,expect", [c[1:] for c in BOUNDARY], ids=[c[0] for c in BOUNDARY])
def test_names_match_on_a_name_boundary_not_a_bare_prefix(
    tmp_path: Path, files: list[tuple[str, str]], changed: list[str], expect: list[str]
) -> None:
    for rel, text in files:
        write(tmp_path, rel, text)
    assert st.select(tmp_path, changed) == expect


def test_an_untracked_directory_is_expanded_to_the_files_under_it(repo: Path) -> None:
    # git status would show "?? src/moshpit/newpkg/"; the selection must pick the files under it, not the directory.
    write(repo, "src/moshpit/newpkg/__init__.py", "")
    write(repo, "src/moshpit/newpkg/mod.py", "M = 1\n")
    write(repo, "tests/test_newpkg.py", "from moshpit.newpkg import mod\n")
    plan = st.plan(repo, "main", "HEAD")
    assert "tests/test_newpkg.py" in plan.selected
    assert "src/moshpit/newpkg/mod.py" in plan.dirty
    assert "src/moshpit/newpkg/__init__.py" in plan.dirty
