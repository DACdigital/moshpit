from moshpit import db
from moshpit.cli import HOST, main


def test_host_is_loopback_only():
    assert HOST == "127.0.0.1"


def test_init_writes_template_and_registers(repo, tmp_path, capsys):
    dbp = tmp_path / "data" / "c.db"  # not next to the repo: the db's folder is denied, and the repo is under tmp_path
    assert main(["init", str(repo), "--name", "Demo", "--db", str(dbp)]) == 0
    assert (repo / ".moshpit" / "project.yaml").exists()
    conn = db.connect(dbp)
    assert conn.execute("SELECT id FROM project").fetchone()["id"] == "demo"
    assert "registered" in capsys.readouterr().out


def test_init_rerun_is_idempotent(repo, tmp_path):
    dbp = tmp_path / "data" / "c.db"
    assert main(["init", str(repo), "--db", str(dbp)]) == 0
    assert main(["init", str(repo), "--db", str(dbp)]) == 0


def test_init_uses_the_path_guard(repo, tmp_path, capsys, monkeypatch):
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text(f"fs:\n  roots: ['{tmp_path / 'elsewhere'}']\n")
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.setenv("MOSHPIT_CONFIG", str(cfg))
    dbp = tmp_path / "c.db"
    assert main(["init", str(repo), "--db", str(dbp)]) == 1
    assert "PATH_OUTSIDE_ROOTS" in capsys.readouterr().err
    assert not (repo / ".moshpit").exists() and not dbp.exists()


def test_init_refuses_when_fs_roots_is_invalid(repo, tmp_path, capsys, monkeypatch):
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text("fs:\n  roots: []\n")
    monkeypatch.setenv("MOSHPIT_CONFIG", str(cfg))
    assert main(["init", str(repo), "--db", str(tmp_path / "c.db")]) == 1
    err = capsys.readouterr().err
    assert "FS_ROOTS_INVALID" in err and "fs.roots" in err
    assert not (repo / ".moshpit").exists()


def test_init_denies_the_folder_the_db_is_in(repo, tmp_path, capsys):
    """The db's folder is the data dir: a repo that holds it is refused, like a registration over the API."""
    dbp = repo / "data" / "c.db"
    assert main(["init", str(repo), "--db", str(dbp)]) == 1
    assert "PATH_DENIED" in capsys.readouterr().err
    assert not (repo / ".moshpit").exists() and not dbp.exists()


def test_init_non_git_dir_fails(tmp_path, capsys):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert main(["init", str(plain), "--db", str(tmp_path / "data" / "c.db")]) == 1
    assert "not a git repository" in capsys.readouterr().err
