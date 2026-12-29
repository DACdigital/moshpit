"""The owns report: scope exceptions per task, read from a moshpit database."""

import json
from pathlib import Path

import pytest

from moshpit import db
from tools import owns_report

NOW = "2026-01-01T00:00:00Z"


def _task(c, tid: str, owns: list[str] | None, role: str = "backend-dev", status: str = "done") -> None:
    c.execute("INSERT INTO task (project_id, id, uid, phase_id, title, status, role_id, branch, created_by,"
              " created_at, owns) VALUES ('p',?,?,'build',?,?,?,?,'planner',?,?)",
              (tid, f"u-{tid}", tid, status, role, f"moshpit/{tid}", NOW,
               None if owns is None else json.dumps(owns)))


def _merge_gate(c, aid: str, tid: str, outside: list[str] | None) -> None:
    payload = {} if outside is None else {"outside_owns": outside}
    c.execute("INSERT INTO approval (project_id, id, uid, gate, title, task_id, payload, configured_mode, mode,"
              " created_at) VALUES ('p',?,?,'merge','m',?,?,'human','human',?)",
              (aid, f"u-{aid}", tid, json.dumps(payload), NOW))


def _review(c, uid: str, tid: str, verdict: str, findings: list[dict]) -> None:
    c.execute("INSERT INTO review (project_id, uid, task_id, verdict, findings, created_at) VALUES ('p',?,?,?,?,?)",
              (uid, tid, verdict, json.dumps(findings), NOW))


@pytest.fixture
def database(tmp_path: Path) -> Path:
    path = tmp_path / "m.db"
    db.init_db(path)
    c = db.connect(path)
    c.execute("INSERT INTO project (id, uid, name, repo_path, created_at) VALUES ('p','up','P','/x',?)", (NOW,))
    _task(c, "T-1", ["app/store.py", "tests/test_store.py"])
    _task(c, "T-2", ["app/"])  # covers T-1's store.py: one overlapping pair of the three
    _task(c, "T-3", ["docs/a.md"])
    _task(c, "T-4", ["other.py"], status="building")  # never reached a merge gate
    _task(c, "T-5", ["tests/acceptance/R-1"], role="test-agent")  # written by moshpit, not the planner
    _task(c, "T-6", ["gone.py"], status="cancelled")
    # T-1 was gated twice: one task, its outside files counted once
    _merge_gate(c, "A-1", "T-1", ["app/__init__.py", "pyproject.toml"])
    _merge_gate(c, "A-2", "T-1", ["app/__init__.py", "tests/conftest.py", "README.md", "app/cli.py"])
    _merge_gate(c, "A-3", "T-2", None)
    _merge_gate(c, "A-4", "T-3", None)
    _merge_gate(c, "A-5", "T-5", ["app/x.py"])
    _review(c, "r1", "T-1", "changes", [{"severity": "should-fix", "file": "app/cli.py"}])
    _review(c, "r2", "T-1", "changes", [{"severity": "blocking", "file": "app/store.py"}])  # owned
    _review(c, "r3", "T-1", "changes", [{"severity": "nit", "file": "other.py"}])  # a nit asks for nothing
    _review(c, "r4", "T-2", "approve", [{"severity": "nit", "file": "README.md"}])
    c.commit()
    c.close()
    return path


def test_exceptions_per_task_and_what_wider_owns_costs(database: Path) -> None:
    r = owns_report.report(database)["p"]
    assert (r["tasks"], r["gated"], r["excepted"]) == (4, 3, 1)
    assert r["outside_files"] == {"package init": 1, "manifest": 1, "test": 1, "docs": 1, "other": 1}
    assert r["owns_per_task"] == 1.25
    assert (r["overlapping_pairs"], r["pairs"]) == (1, 6)
    assert (r["changes_rounds"], r["changes_rounds_outside"]) == (3, 1)


def test_the_command_prints_the_numbers(database: Path, capsys) -> None:
    assert owns_report.main(["--db", str(database)]) == 0
    assert "scope exceptions: 1 of 3 tasks with a merge gate (0.33 per task)" in capsys.readouterr().out


def test_rows_still_in_the_log_are_read_and_the_database_is_not_written(database: Path, tmp_path: Path) -> None:
    """A database of a stopped server can have rows that are only in its -wal file. A writable connection would move
    them into the database file when it closes."""
    writer = db.connect(database)
    writer.execute("PRAGMA wal_autocheckpoint = 0")
    _merge_gate(writer, "A-9", "T-4", ["late.py"])
    writer.commit()
    copy = tmp_path / "copy"
    copy.mkdir()
    for name in ("m.db", "m.db-wal"):
        (copy / name).write_bytes((tmp_path / name).read_bytes())
    writer.close()
    before = (copy / "m.db").read_bytes()
    assert owns_report.report(copy / "m.db")["p"]["excepted"] == 2
    assert (copy / "m.db").read_bytes() == before


def test_a_missing_database_is_refused_and_not_created(tmp_path: Path, capsys) -> None:
    path = tmp_path / "none.db"
    assert owns_report.main(["--db", str(path)]) == 2
    assert not path.exists()
    assert "no database" in capsys.readouterr().err


def test_the_database_must_be_named() -> None:
    with pytest.raises(SystemExit):
        owns_report.main([])
