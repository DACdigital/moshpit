"""A run may keep its transcripts in another config dir than ~/.claude: a seat's claude_config_dir or the server's
CLAUDE_CONFIG_DIR. The read-only gate, the Read deny rules and the sandbox refuse the session store of each. FAKE dirs
only."""

import shutil
from pathlib import Path

import pytest

from moshpit import db, sandbox
from moshpit.api import create_app
from moshpit.runs.manager import deny_read
from moshpit.workers.claude import bash_reads_denied, read_deny_rules
from tests.test_sandbox_isolation import SECRET, World

# Spelled out, not read from the code: a list taken from the code would lose an entry with the entry.
FOLDERS = ["projects", "todos", "sessions"]
SOURCES = ["seat", "second-seat", "env"]
TABLE = [(s, f) for s in SOURCES for f in FOLDERS]
needs_bwrap = pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap is not installed")


def _fill(cfg: Path) -> None:
    for folder in FOLDERS:
        (cfg / folder / "x").mkdir(parents=True)
        (cfg / folder / "x" / "y.jsonl").write_text(SECRET)
    (cfg / "CLAUDE.md").write_text("fine-notes")


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, False)
    monkeypatch.setenv("HOME", str(w.home))
    monkeypatch.delenv("MOSHPIT_DENY_READ", raising=False)
    w.cfg = {s: tmp_path / "cfg" / s for s in SOURCES}
    for cfg in w.cfg.values():
        _fill(cfg)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(w.cfg["env"]))
    monkeypatch.setattr(sandbox, "_protected", [])
    monkeypatch.setattr(sandbox, "_seat_dbs", [], raising=False)
    path = tmp_path / "appdata" / "moshpit.db"
    create_app(path)  # registers the db the seats are read from
    w.conn = db.connect(path)
    for n, source in enumerate(("seat", "second-seat")):  # added after the start of the app
        w.conn.execute("INSERT INTO user (id, uid, name, role, claude_config_dir, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                       (f"u{n}", f"uid{n}", f"u{n}", "owner", str(w.cfg[source]), "2026-01-01"))
    w.conn.commit()
    yield w
    w.conn.close()


def _deny(w):
    return deny_read(w.conn, {"id": "p", "repo_path": str(w.repo)}, w.data)


@pytest.mark.parametrize("source,folder", TABLE)
def test_the_gate_and_the_read_rules_refuse_the_store_of_each_config_dir(world, source, folder):
    store = world.cfg[source] / folder
    deny = _deny(world)
    assert bash_reads_denied(f"cat {store}/x/y.jsonl", deny, str(world.wt))
    assert f"Read(/{store}/**)" in [r for p in deny for r in read_deny_rules(p)]
    assert bash_reads_denied(f"cat {world.cfg[source]}/CLAUDE.md", deny, str(world.wt)) is None


@pytest.mark.parametrize("source,folder", TABLE)
def test_secret_paths_names_the_store_of_each_config_dir(world, source, folder):
    assert world.cfg[source] / folder in sandbox.secret_paths(world.data)


@needs_bwrap
@pytest.mark.parametrize("mode", ["ro", "rw"])
@pytest.mark.parametrize("source,folder", TABLE)
def test_a_bound_config_dir_does_not_show_its_store(world, source, folder, mode):
    cfg = world.cfg[source]
    r = world.run(f"cat '{cfg}/{folder}/x/y.jsonl' 2>&1; true", **{mode: [cfg]})
    assert SECRET not in r.output, r.output


@needs_bwrap
@pytest.mark.parametrize("mode", ["ro", "rw"])
@pytest.mark.parametrize("source,folder", TABLE)
def test_a_dir_inside_a_store_is_not_bound(world, source, folder, mode):
    inner = world.cfg[source] / folder / "x"
    r = world.run(f"cat '{inner}/y.jsonl' 2>&1; true", **{mode: [inner]})
    assert SECRET not in r.output, r.output


@pytest.mark.parametrize("where", [".claude", "cfg-seat", "cfg-env"])
def test_the_target_of_a_symlinked_store_dir_is_refused(world, tmp_path, where):
    cfg = {".claude": world.home / ".claude", "cfg-seat": world.cfg["seat"], "cfg-env": world.cfg["env"]}[where]
    target = tmp_path / "elsewhere"
    (target / "x").mkdir(parents=True)
    (target / "x" / "y.jsonl").write_text(SECRET)
    cfg.mkdir(exist_ok=True)
    shutil.rmtree(cfg / "projects", ignore_errors=True)
    (cfg / "projects").symlink_to(target)
    deny = _deny(world)
    assert f"Read(/{target}/**)" in [r for p in deny for r in read_deny_rules(p)]
    assert bash_reads_denied(f"cat {target}/x/y.jsonl", deny, str(world.wt))
    assert target in sandbox.secret_paths(world.data)


def test_an_unreadable_seat_database_keeps_the_other_dirs_hidden(world, tmp_path, monkeypatch):
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"\xff not a database" * 100)
    monkeypatch.setattr(sandbox, "_seat_dbs", [tmp_path / "missing.db", bad])
    paths = sandbox.secret_paths(world.data)
    assert world.cfg["env"] / "projects" in paths and world.home / ".claude" / "projects" in paths
    assert not (tmp_path / "missing.db").exists()


@pytest.mark.parametrize("value", [b"blob", "nul\0dir", ""])
def test_a_bad_seat_value_does_not_break_the_hidden_list(world, value):
    world.conn.execute("UPDATE user SET claude_config_dir = ? WHERE id = 'u0'", (value,))
    world.conn.commit()
    assert world.cfg["second-seat"] / "projects" in sandbox.secret_paths(world.data)


@needs_bwrap
@pytest.mark.parametrize("mode", ["ro", "rw"])
def test_a_command_still_runs_when_a_store_dir_is_a_symlink_under_a_bound_config_dir(world, tmp_path, mode):
    cfg = world.cfg["seat"]
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "y.jsonl").write_text(SECRET)
    shutil.rmtree(cfg / "projects")
    (cfg / "projects").symlink_to(target)
    r = world.run(f"echo ran; cat '{cfg}/projects/y.jsonl' 2>&1; true", **{mode: [cfg]})
    assert "ran" in r.output and SECRET not in r.output, f"{r.output} {r.reason}"
