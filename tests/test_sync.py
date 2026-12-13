import pytest

from moshpit.loader import LoadError
from moshpit.sync import ProjectExists, sync_project
from moshpit.template import head_commit, write_template


def count(conn, table):
    return conn.execute(f"SELECT COUNT(*) c FROM {table}").fetchone()["c"]


def test_sync_fills_tables(conn, repo):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    p = conn.execute("SELECT * FROM project").fetchone()
    assert p["id"] == "demo" and p["synced_commit"] == head_commit(repo)
    assert p["max_parallel_agents"] == 30 and p["queue_at"] == 0.85
    assert p["autonomy"] == "supervised" and p["lead_role"] == "lead"
    assert p["current_phase"] == "discovery"
    assert count(conn, "phase") == 3 and count(conn, "role") == 16
    assert count(conn, "agent") == 16 and count(conn, "rule_set") == 3 and count(conn, "gate_rule") > 5
    phases = {r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM phase")}
    assert phases == {"discovery": "active", "design": "pending", "build": "pending"}
    assert conn.execute("SELECT mcp_servers FROM role WHERE id='qa'").fetchone()[0] == "[]"


def test_resync_keeps_runtime_state_and_updates_cache(conn, repo):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    conn.execute("UPDATE agent SET status='running', step='busy' WHERE id='A-05'")
    conn.execute("UPDATE phase SET status='done' WHERE id='discovery'")
    f = repo / ".moshpit" / "rules" / "process.md"
    f.write_text("- new rule\n")
    sync_project(conn, repo)
    assert conn.execute("SELECT status, step FROM agent WHERE id='A-05'").fetchone()[:] == ("running", "busy")
    assert conn.execute("SELECT status FROM phase WHERE id='discovery'").fetchone()[0] == "done"
    assert conn.execute("SELECT body FROM rule_set WHERE id='process'").fetchone()[0] == "- new rule"
    assert count(conn, "agent") == 16


def test_bad_files_change_nothing(conn, repo):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    (repo / ".moshpit" / "gates.yaml").write_text("autonomy: sideways\n")
    with pytest.raises(LoadError):
        sync_project(conn, repo)
    assert count(conn, "role") == 16


def test_other_repo_with_same_id_is_refused(conn, repo, tmp_path):
    write_template(repo, "Demo")
    sync_project(conn, repo)
    from tests.conftest import run_git
    other = tmp_path / "other"
    other.mkdir()
    run_git(other, "init", "-q", "-b", "main")
    write_template(other, "Demo")
    with pytest.raises(ProjectExists):
        sync_project(conn, other)


def test_lead_avg_context_max_loads_and_syncs(conn, repo):
    write_template(repo, "Demo")
    y = repo / ".moshpit" / "project.yaml"
    y.write_text(y.read_text() + "lead:\n  avg_context_max: 90000\n")
    from moshpit.loader import load_definition
    assert load_definition(repo).project.lead.avg_context_max == 90000
    import subprocess
    subprocess.run(["git", "-C", str(repo), "commit", "-qam", "lead limit"], check=True)
    sync_project(conn, repo)
