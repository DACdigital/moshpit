"""tools/check_schema_versions.py: schema versions follow merge order."""

import subprocess
import sys
from pathlib import Path

import pytest

from tools import check_schema_versions as csv

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = "src/moshpit/db.py"


def make_db(sv: int, cols=(), doc: str = "v2 adds a. v20 adds b.", widen_doc: str = "v4 added x.") -> str:
    """A small db.py: cols is a list of (table, column, label or None)."""
    rows = "".join(
        f'        ("{t}", "{c}", "TEXT"),' + (f"  # v{v}" if v else "") + "\n" for t, c, v in cols
    )
    return (
        f"SCHEMA_VERSION = {sv}\n\n\n"
        "def _add_columns(conn):\n"
        f'    """{doc}"""\n'
        "    for table, column, decl in (\n"
        f"{rows}"
        "    ):\n"
        "        pass\n\n\n"
        "def _widen_checks(conn, schema):\n"
        f'    """{widen_doc}"""\n'
    )


BASE_COLS = [("run", "model", None), ("run", "context_tokens", 20), ("run", "context_window", None)]
BASE = make_db(20, BASE_COLS)


def problems(head: str, base: str = BASE) -> list[str]:
    return csv.check(base, head)


def test_unchanged_passes():
    assert problems(BASE) == []


def test_unrelated_text_change_passes():
    assert problems(BASE + "\n# something else\n") == []


def test_new_migration_above_main_passes():
    head = make_db(21, BASE_COLS + [("task", "pr_url", 21)], doc="v2 adds a. v20 adds b. v21 adds c.")
    assert problems(head) == []


def test_two_new_versions_pass():
    head = make_db(22, BASE_COLS + [("task", "a", 21), ("task", "b", 22)], doc="v2 adds a. v20 adds b. v21 adds c. v22 adds d.")
    assert problems(head) == []


def test_version_raised_without_new_migration_passes():
    assert problems(make_db(21, BASE_COLS)) == []


def test_lower_schema_version_fails():
    errs = problems(make_db(19, BASE_COLS))
    assert any("lower" in e and "19" in e and "20" in e for e in errs)


def test_duplicate_comment_label_fails():
    head = make_db(21, BASE_COLS + [("task", "a", 21), ("task", "b", 21)])
    assert any("v21" in e and "more than once" in e for e in problems(head))


def test_duplicate_docstring_label_fails():
    head = make_db(21, BASE_COLS + [("task", "a", 21)], doc="v2 adds a. v20 adds b. v21 adds c. v21 adds d.")
    assert any("v21" in e and "more than once" in e for e in problems(head))


def test_gap_in_new_versions_fails():
    head = make_db(23, BASE_COLS + [("task", "a", 21), ("task", "b", 23)])
    assert any("v22" in e and "missing" in e for e in problems(head))


def test_schema_version_does_not_reach_newest_label_fails():
    head = make_db(21, BASE_COLS + [("task", "a", 21), ("task", "b", 22)])
    assert any("v22" in e and "SCHEMA_VERSION" in e for e in problems(head))


def test_schema_version_beyond_newest_label_fails():
    head = make_db(23, BASE_COLS + [("task", "a", 21), ("task", "b", 22)])
    assert any("v23" in e and "missing" in e for e in problems(head))


def test_new_label_not_above_main_fails():
    head = make_db(21, BASE_COLS + [("task", "a", 20)])
    assert any("v20" in e and "not above" in e for e in problems(head))


def test_new_label_in_docstring_not_above_main_fails():
    head = make_db(21, BASE_COLS, doc="v2 adds a. v20 adds b. v19 adds c.")
    assert any("v19" in e and "not above" in e for e in problems(head))


def test_new_label_without_raising_version_fails():
    head = make_db(20, BASE_COLS + [("task", "a", 21)])
    assert any("SCHEMA_VERSION was not raised" in e for e in problems(head))


def test_new_column_without_raising_version_fails():
    head = make_db(20, BASE_COLS + [("task", "a", None)])
    errs = problems(head)
    assert any("SCHEMA_VERSION was not raised" in e and "task.a" in e for e in errs)


def test_new_column_with_raised_version_passes_without_label():
    assert problems(make_db(21, BASE_COLS + [("task", "a", None)])) == []


def test_no_python_import_of_the_package():
    # The script reads the file; it must not need the package to import.
    assert "import moshpit" not in (ROOT / "tools" / "check_schema_versions.py").read_text()
    assert "from moshpit" not in (ROOT / "tools" / "check_schema_versions.py").read_text()


def test_unparsable_schema_version_is_an_error():
    with pytest.raises(csv.CannotParse):
        csv.check(BASE, "x = 1\n")


# --- the git side: a tiny repo in tmp_path


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout


def commit(repo: Path, text: str, msg: str) -> None:
    f = repo / DB_PATH
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "main")
    commit(tmp_path, BASE, "base")
    git(tmp_path, "checkout", "-q", "-b", "feature")
    return tmp_path


def run_cli(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(ROOT / "tools" / "check_schema_versions.py"), "--repo", str(repo), *args],
        capture_output=True, text=True,
    )


def test_cli_passes_when_nothing_changed(repo):
    r = run_cli(repo, "--base", "main")
    assert r.returncode == 0, r.stdout + r.stderr


def test_cli_passes_for_a_new_migration(repo):
    commit(repo, make_db(21, BASE_COLS + [("task", "a", 21)]), "migrate")
    assert run_cli(repo, "--base", "main").returncode == 0


def test_cli_fails_when_main_moved_to_the_same_version(repo):
    commit(repo, make_db(21, BASE_COLS + [("task", "a", 21)]), "migrate")
    git(repo, "checkout", "-q", "main")
    commit(repo, make_db(21, BASE_COLS + [("task", "other", 21)]), "other migrate")
    git(repo, "checkout", "-q", "feature")
    git(repo, "merge", "-q", "-X", "theirs", "main", "-m", "merge main")
    commit(repo, make_db(21, BASE_COLS + [("task", "a", 21)]), "keep ours")
    r = run_cli(repo, "--base", "main")
    assert r.returncode == 1
    assert "v21" in r.stdout and "not above" in r.stdout


def test_cli_fails_for_a_new_column_without_a_raise(repo):
    commit(repo, make_db(20, BASE_COLS + [("task", "a", None)]), "column")
    r = run_cli(repo, "--base", "main")
    assert r.returncode == 1
    assert "not raised" in r.stdout


def test_cli_reads_the_head_from_a_ref(repo):
    commit(repo, make_db(20, BASE_COLS + [("task", "a", None)]), "column")
    git(repo, "checkout", "-q", "main")
    assert run_cli(repo, "--base", "main", "--head", "feature").returncode == 1
    assert run_cli(repo, "--base", "main", "--head", "main").returncode == 0


def test_cli_exit_2_for_an_unknown_base(repo):
    r = run_cli(repo, "--base", "origin/nope")
    assert r.returncode == 2
    assert "origin/nope" in r.stderr
