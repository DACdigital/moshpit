from moshpit import db
from moshpit.cli import HOST, main


def test_host_is_loopback_only():
    assert HOST == "127.0.0.1"


def test_init_writes_template_and_registers(repo, tmp_path, capsys):
    dbp = tmp_path / "db" / "c.db"
    assert main(["init", str(repo), "--name", "Demo", "--db", str(dbp)]) == 0
    assert (repo / ".moshpit" / "project.yaml").exists()
    conn = db.connect(dbp)
    assert conn.execute("SELECT id FROM project").fetchone()["id"] == "demo"
    assert "registered" in capsys.readouterr().out


def test_init_rerun_is_idempotent(repo, tmp_path):
    dbp = tmp_path / "db" / "c.db"
    assert main(["init", str(repo), "--db", str(dbp)]) == 0
    assert main(["init", str(repo), "--db", str(dbp)]) == 0


def test_init_non_git_dir_fails(tmp_path, capsys):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert main(["init", str(plain), "--db", str(tmp_path / "db" / "c.db")]) == 1
    assert "not a git repository" in capsys.readouterr().err
