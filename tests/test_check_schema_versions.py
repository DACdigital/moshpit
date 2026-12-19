"""tools/check_schema_versions.py: schema versions follow merge order."""

import subprocess
import sys
from pathlib import Path

import pytest

from tools import check_schema_versions as csv

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = "src/moshpit/db.py"


def make_db(
    sv: int, cols=(), doc: str = "v2 adds a. v20 adds b.", widen_doc: str = "v4 added x.",
    wanted: str = '{"approval": ("\'question\'",)}', decl: str = "TEXT",
) -> str:
    """A small db.py: cols is a list of (table, column, label or None)."""
    rows = "".join(
        f'        ("{t}", "{c}", "{decl}"),' + (f"  # v{v}" if v else "") + "\n" for t, c, v in cols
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
        f"    wanted = {wanted}\n"
    )


BASE_COLS = [("run", "model", None), ("run", "context_tokens", 20), ("run", "context_window", None)]
BASE = make_db(20, BASE_COLS)
BASE_SQL = "-- the schema\nCREATE TABLE IF NOT EXISTS a (\n  x INT -- a note\n);\nCREATE INDEX IF NOT EXISTS i ON a (x);\n"


def problems(head: str, base: str = BASE, head_sql: str = BASE_SQL, base_sql: str = BASE_SQL) -> list[str]:
    return csv.check(base, head, base_sql, head_sql)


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


def test_version_raised_without_new_migration_fails():
    errs = problems(make_db(21, BASE_COLS))
    assert any("SCHEMA_VERSION raised with no schema change" in e for e in errs)


def test_version_raised_with_a_schema_sql_change_passes():
    assert problems(make_db(21, BASE_COLS), head_sql=BASE_SQL + "CREATE TABLE b (y INT);\n") == []


def test_new_table_in_schema_sql_fails():
    errs = problems(BASE, head_sql=BASE_SQL + "CREATE TABLE IF NOT EXISTS b (y INT);\n")
    assert any("schema changed but SCHEMA_VERSION was not raised" in e for e in errs)


def test_new_index_in_schema_sql_fails():
    errs = problems(BASE, head_sql=BASE_SQL + "CREATE INDEX IF NOT EXISTS j ON a (x);\n")
    assert any("schema changed but SCHEMA_VERSION was not raised" in e for e in errs)


def test_new_trigger_in_schema_sql_fails():
    sql = BASE_SQL + "CREATE TRIGGER t AFTER INSERT ON a BEGIN SELECT 1; END;\n"
    assert any("not raised" in e for e in problems(BASE, head_sql=sql))


def test_changed_statement_in_schema_sql_fails():
    sql = BASE_SQL.replace("x INT", "x TEXT")
    assert any("not raised" in e for e in problems(BASE, head_sql=sql))


def test_dropped_statement_in_schema_sql_fails():
    assert any("not raised" in e for e in problems(BASE, head_sql=BASE_SQL.split("CREATE INDEX")[0]))


def test_comment_and_whitespace_only_change_in_schema_sql_passes():
    sql = "-- another title\n\n" + BASE_SQL.replace("-- a note", "-- a new note").replace("  x INT", "x    INT") + "-- end\n"
    assert problems(BASE, head_sql=sql) == []


QUOTED_SQL = "CREATE TABLE a (x TEXT DEFAULT '--a', y INT);\n"


def test_change_inside_a_string_that_looks_like_a_comment_fails():
    errs = problems(BASE, base_sql=QUOTED_SQL, head_sql=QUOTED_SQL.replace("'--a'", "'--b'"))
    assert any("not raised" in e for e in errs)


def test_escaped_quote_does_not_end_the_string():
    base = "CREATE TABLE a (x TEXT DEFAULT 'it''s -- one');\n"
    errs = problems(BASE, base_sql=base, head_sql=base.replace("one", "two"))
    assert any("not raised" in e for e in errs)


def test_comment_after_a_string_is_still_stripped():
    assert problems(BASE, base_sql=QUOTED_SQL, head_sql=QUOTED_SQL + "-- note\n") == []
    assert problems(BASE, base_sql=QUOTED_SQL, head_sql=QUOTED_SQL.replace("y INT);", "y INT); -- n 'q")) == []


def test_semicolon_inside_a_string_does_not_split():
    assert csv.statements("INSERT INTO a VALUES ('x; y'); SELECT 1;") == frozenset(
        {"INSERT INTO a VALUES ('x; y')", "SELECT 1"}
    )


TRIGGER_SQL = "CREATE TRIGGER t BEFORE UPDATE ON a\nBEGIN SELECT RAISE(ABORT, 'ro'); SELECT 2; END;\nCREATE TABLE b (y INT);\n"


def test_trigger_is_one_statement():
    assert csv.statements(TRIGGER_SQL) == frozenset(
        {"CREATE TRIGGER t BEFORE UPDATE ON a BEGIN SELECT RAISE(ABORT, 'ro'); SELECT 2; END", "CREATE TABLE b (y INT)"}
    )


def test_trigger_body_change_fails():
    errs = problems(BASE, base_sql=TRIGGER_SQL, head_sql=TRIGGER_SQL.replace("SELECT 2", "SELECT 3"))
    assert any("not raised" in e for e in errs)


def test_begin_end_inside_a_string_or_a_comment_is_not_a_body():
    sql = "CREATE TABLE a (x TEXT DEFAULT 'BEGIN'); -- BEGIN\nCREATE TABLE b (y INT);\n"
    assert csv.statements(sql) == frozenset({"CREATE TABLE a (x TEXT DEFAULT 'BEGIN')", "CREATE TABLE b (y INT)"})


def test_case_when_end_does_not_close_a_trigger_early():
    sql = "CREATE TRIGGER t AFTER INSERT ON a BEGIN SELECT CASE WHEN 1 THEN 2 END; SELECT 3; END;\nCREATE TABLE b (y INT);\n"
    assert len(csv.statements(sql)) == 2


def test_real_schema_triggers_are_one_statement_each():
    stmts = csv.statements((ROOT / "src/moshpit/schema.sql").read_text())
    triggers = [s for s in stmts if s.startswith("CREATE TRIGGER")]
    assert len(triggers) == 2
    assert all(s.endswith("END") and s.count("BEGIN") == 1 for s in triggers)
    assert not any(s.startswith(("SELECT", "BEGIN", "END")) for s in stmts)


@pytest.mark.parametrize("which", ["base", "head"])
def test_empty_schema_sql_is_an_error(which):
    sql = {"base_sql": BASE_SQL, "head_sql": BASE_SQL, which + "_sql": "-- only a comment\n"}
    with pytest.raises(csv.CannotParse, match="schema.sql"):
        csv.check(BASE, BASE, **sql)


def test_changed_widen_marker_fails():
    head = make_db(20, BASE_COLS, wanted='{"approval": ("\'question\'", "\'mcp\'")}')
    errs = problems(head)
    assert any("schema changed but SCHEMA_VERSION was not raised" in e and "_widen_checks" in e for e in errs)


def test_changed_widen_marker_with_raised_version_passes():
    head = make_db(21, BASE_COLS, wanted='{"approval": ("\'question\'", "\'mcp\'")}')
    assert problems(head) == []


def test_changed_column_declaration_fails():
    errs = problems(make_db(20, BASE_COLS, decl="INTEGER"))
    assert any("schema changed but SCHEMA_VERSION was not raised" in e for e in errs)


def test_new_widen_label_without_raising_version_fails():
    head = make_db(20, BASE_COLS, widen_doc="v4 added x. v21 added y.")
    assert any("not raised" in e for e in problems(head))


def test_new_widen_label_with_raised_version_passes():
    head = make_db(21, BASE_COLS, widen_doc="v4 added x. v21 added y.")
    assert problems(head, head_sql=BASE_SQL + "CREATE TABLE b (y INT);\n") == []


def test_missing_add_columns_is_an_error():
    head = BASE.replace("def _add_columns", "def _renamed")
    with pytest.raises(csv.CannotParse, match="_add_columns"):
        problems(head)


def test_add_columns_without_rows_is_an_error():
    with pytest.raises(csv.CannotParse, match="_add_columns"):
        problems(make_db(20, ()))


def test_real_files_parse():
    parsed = csv.parse((ROOT / DB_PATH).read_text())
    assert isinstance(parsed.version, int)
    assert len(parsed.columns) >= 28  # the real file has 28 rows today; the review's 40 was a miscount
    assert parsed.labels
    assert csv.statements((ROOT / "src/moshpit/schema.sql").read_text())
    assert parsed.wanted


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


@pytest.mark.parametrize(
    "doc",
    [
        "v2 adds a. v20 added b.",  # adds -> added
        "v2 adds a. v20 adds bee.",  # a typo fix
        "v2 adds a. v20 adds b (ticket 12).",  # a tracker id added or removed
        "v2 adds a. v20 adds b, with a longer reason.",
    ],
)
def test_reworded_docstring_sentence_without_a_bump_passes(doc):
    assert problems(make_db(20, BASE_COLS, doc=doc)) == []
    assert problems(make_db(20, BASE_COLS, doc=doc), base=make_db(20, BASE_COLS, doc="v2 adds a. v20 adds b (ticket 12).")) == []


def test_reworded_widen_sentence_without_a_bump_passes():
    assert problems(make_db(20, BASE_COLS, widen_doc="v4 adds x, reworded.")) == []


def test_sentence_moved_from_the_old_function_name_is_not_new():
    base = BASE.replace("def _widen_checks", "def _widen_gates")
    assert problems(BASE, base=base) == []


def test_new_docstring_label_without_a_bump_fails():
    head = make_db(20, BASE_COLS, doc="v2 adds a. v20 adds b. v21 added c.")
    errs = problems(head)
    assert any("not raised" in e and "v21" in e for e in errs)
    assert not any("Rebase" in e for e in errs)


def test_extra_sentence_for_an_old_label_without_a_bump_fails():
    head = make_db(20, BASE_COLS, doc="v2 adds a. v20 adds b. v2 adds c.")
    assert problems(head) != []


def test_extra_sentence_for_an_old_label_is_counted_as_new():
    # the count of v20 sentences rises from 1 to 2 and v20 is not above the base
    head = make_db(21, BASE_COLS, doc="v2 adds a. v20 adds b. v20 adds c.")
    assert any("v20" in e and "not above" in e for e in problems(head, head_sql=BASE_SQL + "CREATE TABLE b (y INT);\n"))


SCAN_LIMIT = 10  # seconds; a scanner that cannot finish must fail the test, not hang CI

_SCAN_CODE = (
    "import importlib.util, sys\n"
    "spec = importlib.util.spec_from_file_location('scan_target', sys.argv[1])\n"
    "mod = importlib.util.module_from_spec(spec)\n"
    "sys.modules['scan_target'] = mod\n"
    "spec.loader.exec_module(mod)\n"
    "try:\n"
    "    mod.statements(sys.argv[2])\n"
    "except mod.CannotParse as e:\n"
    "    print('CannotParse: ' + str(e))\n"
    "else:\n"
    "    print('OK')\n"
)


def scan(sql: str) -> str:
    """Run `statements` on the module under test in a child process with a time limit; return what it printed."""
    try:
        done = subprocess.run([sys.executable, "-c", _SCAN_CODE, csv.__file__, sql], capture_output=True, text=True,
                              timeout=SCAN_LIMIT, check=False)
    except subprocess.TimeoutExpired:
        pytest.fail(f"statements() did not finish in {SCAN_LIMIT} s on {sql!r}")
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.mark.parametrize("sql", ["CREATE TABLE a (x TEXT DEFAULT 'oops);\nCREATE TABLE b (y INT);\n",
                                 'CREATE TABLE a (x TEXT DEFAULT "oops);\n',
                                 "'", '"', "CREATE TABLE a (x INT); -- '\n'"])
def test_unterminated_string_is_an_error(sql):
    assert scan(sql).startswith("CannotParse: schema.sql has an unterminated")


def test_trigger_closed_by_end_at_end_of_file_without_semicolon():
    sql = "CREATE TRIGGER t AFTER INSERT ON a BEGIN SELECT 1; END"
    assert csv.statements(sql) == frozenset({"CREATE TRIGGER t AFTER INSERT ON a BEGIN SELECT 1; END"})


def test_unclosed_trigger_body_is_an_error():
    sql = "CREATE TRIGGER t AFTER INSERT ON a BEGIN SELECT 1;\nCREATE TABLE b (y INT);\n"
    with pytest.raises(csv.CannotParse, match="BEGIN"):
        csv.statements(sql)


def test_unterminated_string_in_schema_sql_is_an_error_for_check():
    with pytest.raises(csv.CannotParse):
        problems(BASE, head_sql=BASE_SQL + "CREATE TABLE b (y TEXT DEFAULT 'x);\n")


def test_block_comment_edit_passes():
    base = "CREATE TABLE a (x INT /* old note */);\n"
    assert problems(BASE, base_sql=base, head_sql=base.replace("old", "a longer new")) == []
    assert problems(BASE, base_sql=base, head_sql="/* a header */\n" + base + "/* end */\n") == []


def test_block_comment_with_an_apostrophe_does_not_open_a_string():
    sql = "/* don't */ CREATE TABLE a (x INT); CREATE TABLE b (y INT);\n"
    assert len(csv.statements(sql)) == 2
    base = "CREATE TABLE a (x INT);\n"
    assert problems(BASE, base_sql=base, head_sql="/* don't */\n" + base) == []


def test_block_comment_markers_inside_a_string_or_line_comment_are_kept_or_ignored():
    assert csv.statements("CREATE TABLE a (x TEXT DEFAULT '/* x */');") == frozenset(
        {"CREATE TABLE a (x TEXT DEFAULT '/* x */')"}
    )
    assert csv.statements("CREATE TABLE a (x INT); -- /* not a comment\nCREATE TABLE b (y INT);") == frozenset(
        {"CREATE TABLE a (x INT)", "CREATE TABLE b (y INT)"}
    )
    assert csv.statements("/* a -- b */ CREATE TABLE a (x INT);") == frozenset({"CREATE TABLE a (x INT)"})


def test_block_comment_change_inside_a_trigger_body_passes():
    base = "CREATE TRIGGER t AFTER INSERT ON a BEGIN /* x; y */ SELECT 1; END;\n"
    assert problems(BASE, base_sql=base, head_sql=base.replace("x; y", "z")) == []


def test_unterminated_block_comment_is_an_error():
    assert scan("CREATE TABLE a (x INT); /* never closed\n").startswith("CannotParse: schema.sql has an unterminated /*")
    assert scan("/*").startswith("CannotParse: schema.sql has an unterminated /*")


def test_line_comment_at_end_of_file_without_newline_finishes():
    assert scan("CREATE TABLE a (x INT); -- last line, no newline") == "OK"


def test_unclosed_trigger_body_is_an_error_and_finishes():
    assert scan("CREATE TRIGGER t AFTER INSERT ON a BEGIN SELECT 1;").startswith("CannotParse: schema.sql has a CREATE TRIGGER")


def test_bump_of_five_with_a_new_table_and_no_label_fails():
    errs = problems(make_db(25, BASE_COLS), head_sql=BASE_SQL + "CREATE TABLE b (y INT);\n")
    assert any("exactly" in e and "21" in e for e in errs)


def test_bump_of_five_with_a_new_column_and_no_label_fails():
    errs = problems(make_db(25, BASE_COLS + [("task", "a", None)]))
    assert any("exactly" in e and "21" in e for e in errs)


def test_bump_of_one_with_a_new_table_and_no_label_passes():
    assert problems(make_db(21, BASE_COLS), head_sql=BASE_SQL + "CREATE TABLE b (y INT);\n") == []


def test_no_python_import_of_the_package():
    # The script reads the file; it must not need the package to import.
    assert "import moshpit" not in (ROOT / "tools" / "check_schema_versions.py").read_text()
    assert "from moshpit" not in (ROOT / "tools" / "check_schema_versions.py").read_text()


def test_unparsable_schema_version_is_an_error():
    with pytest.raises(csv.CannotParse):
        csv.check(BASE, "x = 1\n", BASE_SQL, BASE_SQL)


# --- the git side: a tiny repo in tmp_path


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout


def commit(repo: Path, text: str, msg: str, sql: str = BASE_SQL) -> None:
    f = repo / DB_PATH
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    (repo / "src/moshpit/schema.sql").write_text(sql)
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


def test_cli_fails_for_a_schema_sql_change_without_a_raise(repo):
    commit(repo, BASE, "table", sql=BASE_SQL + "CREATE TABLE b (y INT);\n")
    r = run_cli(repo, "--base", "main")
    assert r.returncode == 1
    assert "schema changed but SCHEMA_VERSION was not raised" in r.stdout


def test_cli_passes_for_a_comment_only_schema_sql_change(repo):
    commit(repo, BASE, "comment", sql=BASE_SQL + "-- more\n")
    assert run_cli(repo, "--base", "main").returncode == 0


def test_cli_schema_path_option(repo):
    other = repo / "other.sql"
    other.write_text("CREATE TABLE z (q INT);\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "other")
    assert run_cli(repo, "--base", "main", "--schema-path", "other.sql").returncode == 2  # absent on the base


def test_cli_exit_2_when_add_columns_has_no_rows(repo):
    commit(repo, make_db(20, ()), "empty")
    r = run_cli(repo, "--base", "main")
    assert r.returncode == 2
    assert "_add_columns" in r.stderr


def test_cli_exit_2_for_an_empty_schema_sql(repo):
    commit(repo, BASE, "empty", sql="-- nothing\n")
    r = run_cli(repo, "--base", "main")
    assert r.returncode == 2
    assert "schema.sql" in r.stderr


def test_cli_exit_2_for_an_empty_schema_sql_on_the_base(repo):
    git(repo, "checkout", "-q", "main")
    commit(repo, BASE, "empty base", sql="")
    git(repo, "checkout", "-q", "feature")
    git(repo, "merge", "-q", "main", "-m", "merge main")
    assert (repo / "src/moshpit/schema.sql").read_text() == ""
    assert run_cli(repo, "--base", "main").returncode == 2


def test_cli_exit_2_for_an_unknown_base(repo):
    r = run_cli(repo, "--base", "origin/nope")
    assert r.returncode == 2
    assert "origin/nope" in r.stderr
