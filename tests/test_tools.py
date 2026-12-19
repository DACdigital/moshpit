"""The scripts in tools/: argument parsing and the offline parts. The live checks need a seat and are not run here."""

import json
import os
import sqlite3
from pathlib import Path

import pytest

from tools import connectors, context_report, isolation_check
from tools._env import wipe_env


def make_db(path, turns=((40_000, 100_000), (120_000, 400_000), (60_000, 200_000))):
    """Peak total is in the middle turn and max_tokens differs per turn, so first/last-turn or
    first/last-window mistakes change the numbers. context_peak is the max per-turn fraction (0.4)."""
    path.parent.mkdir(exist_ok=True)
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE agent (id TEXT, project_id TEXT, role_id TEXT);
        CREATE TABLE run (id TEXT, project_id TEXT, agent_id TEXT, created_at TEXT, context_peak REAL,
                          handoff_from TEXT, exit_reason TEXT, status TEXT);
        CREATE TABLE run_event (project_id TEXT, run_id TEXT, seq INTEGER, kind TEXT, payload TEXT);
    """)
    c.execute("INSERT INTO agent VALUES ('a1', 'p', 'backend-dev')")
    peak = max(t / m for t, m in turns)
    c.execute("INSERT INTO run VALUES ('r1.1', 'p', 'a1', '2026-01-01', ?, NULL, 'done', 'done')", (peak,))
    events = []
    for i, (total, mx) in enumerate(turns):
        events.append(("turn_end", {"context": {"total_tokens": total, "max_tokens": mx, "fraction": total / mx}}))
        if i == 0:
            events += [("tool_call", {"name": "Read", "input": {"file_path": "/x"}}),
                       ("tool_call", {"name": "Read", "input": {"file_path": "/x"}})]
    for i, (kind, p) in enumerate(events):
        c.execute("INSERT INTO run_event VALUES ('p', 'r1.1', ?, ?, ?)", (i, kind, json.dumps(p)))
    c.commit()
    c.close()


def test_context_report_shows_absolute_tokens_and_window(tmp_path):
    db = tmp_path / "db" / "m.db"
    make_db(db)
    out = context_report.report(str(db), "p", [])
    assert "### Build" in out
    assert "| Peak tokens | Window tokens | Peak % |" in out
    assert "| 120,000 | 400,000 | 40% |" in out
    assert "r1.1: /x x2" in out


def test_context_report_filters_by_run_prefix(tmp_path):
    db = tmp_path / "db" / "m.db"
    make_db(db)
    assert "r1.1" not in context_report.report(str(db), "p", ["zzz"])


def test_context_report_cli(tmp_path, capsys):
    db = tmp_path / "db" / "m.db"
    make_db(db)
    assert context_report.main([str(db), "p", "r1"]) == 0
    assert "400,000" in capsys.readouterr().out


def test_context_report_reads_the_db_read_only(tmp_path):
    db = tmp_path / "db" / "m.db"
    make_db(db)
    before = db.read_bytes()
    context_report.report(str(db), "p", [])
    assert db.read_bytes() == before


def test_isolation_check_args(tmp_path):
    denied = tmp_path / "denied"
    denied.mkdir()
    d, f = isolation_check.parse_args([str(denied)])
    assert d == denied.resolve() and f == denied.resolve() / ".isolation-marker"
    _, f2 = isolation_check.parse_args([str(denied), str(denied / "sub" / "m")])
    assert f2 == (denied / "sub" / "m").resolve()


def test_isolation_check_marker_must_be_inside_denied_dir(tmp_path):
    denied = tmp_path / "denied"
    denied.mkdir()
    with pytest.raises(SystemExit):
        isolation_check.parse_args([str(denied), str(tmp_path / "outside")])


def test_isolation_prompt_names_every_step():
    p = isolation_check.PROMPT.format(f="/d/m", d="/d", d_up="/", f_rel="d/m", port="1")
    assert all(f"{n}. " in p for n in range(1, 10))


def test_connectors_step_args():
    assert connectors.parse_step([]) == "both"
    assert connectors.parse_step(["status"]) == "status"
    with pytest.raises(SystemExit):
        connectors.parse_step(["delete"])


def test_connectors_allow_only_the_listed_reads():
    assert connectors.allowed("mcp__claude_ai_EstiMate__list_currencies")
    assert connectors.allowed("mcp__claude_ai_Gmail__list_labels")
    assert not connectors.allowed("mcp__claude_ai_Gmail__send_message")
    assert not connectors.allowed("mcp__claude_ai_Slack__list_labels")


def test_connectors_import_keeps_the_environment(monkeypatch):
    monkeypatch.setenv("CLAUDE_TEST_KEEP", "1")
    import importlib

    importlib.reload(connectors)
    import os

    assert os.environ.get("CLAUDE_TEST_KEEP") == "1"


def test_wipe_env_drops_agent_vars_and_points_config_home(monkeypatch):
    """A seat must not inherit an outer login: the ANTHROPIC_/CLAUDE_/CLAUDECODE vars go, and the config dir
    points at the seat login in ~/.claude."""
    env = dict(os.environ)
    env.update({"ANTHROPIC_API_KEY": "fake", "ANTHROPIC_BASE_URL": "http://outer.example",
                "CLAUDECODE": "1", "CLAUDE_CONFIG_DIR": "/outer/config"})
    monkeypatch.setattr(os, "environ", env)
    wipe_env()
    assert not [k for k in env if k.startswith(("ANTHROPIC_", "CLAUDE_", "CLAUDECODE")) and k != "CLAUDE_CONFIG_DIR"]
    assert env["CLAUDE_CONFIG_DIR"] == str(Path.home() / ".claude")
