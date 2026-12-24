"""A run may use another config dir than ~/.claude: a seat's claude_config_dir or the server's CLAUDE_CONFIG_DIR.
The read-only gate, the Read deny rules and the sandbox refuse the private entries of each (the session store, the
login file, the history and caches) and leave the notes, settings and skills readable. FAKE dirs only."""

import asyncio
import json
import shutil
from pathlib import Path

import pytest

from moshpit import db, sandbox
from moshpit.api import create_app
from moshpit.runs.manager import deny_read
from moshpit.workers.claude import bash_reads_denied, read_deny_rules
from tests.run_env import Env
from tests.test_runs import finish_behavior
from tests.test_seat_runs import add_user, set_owner
from tests.test_sandbox_isolation import SECRET, World

# Spelled out, not read from the code: a list taken from the code would lose an entry with the entry.
DIRS = ["projects", "todos", "sessions", "paste-cache", "file-history", "debug", "backups", "daemon", "ide", "ssh",
        "jobs", "child-logs", "uploads", "image-cache", "feedback-bundles", "usage-data", "plans", "tasks",
        "teams", "agent-memory"]
FILES = ["history.jsonl", ".credentials.json", ".claude.json", "remote-settings.json"]
OPEN = ["CLAUDE.md", "settings.json", "skills/s/SKILL.md"]
SOURCES = ["default", "seat", "second-seat", "env"]
TABLE = [(s, n) for s in SOURCES for n in DIRS + FILES]
needs_bwrap = pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap is not installed")


def _file(cfg: Path, name: str) -> Path:
    """The file that holds the fake secret of the entry `name`."""
    return cfg / name / "x" / "y.jsonl" if name in DIRS else cfg / name


def _fill(cfg: Path) -> None:
    for name in DIRS + FILES:
        _file(cfg, name).parent.mkdir(parents=True, exist_ok=True)
        _file(cfg, name).write_text(SECRET)
    for rel in OPEN:
        (cfg / rel).parent.mkdir(parents=True, exist_ok=True)
        (cfg / rel).write_text("fine-notes")


def _rules(deny) -> list[str]:
    return [r for p in deny for r in read_deny_rules(p)]


def _rule(path: Path) -> str:
    return f"Read(/{path}/**)" if path.is_dir() else f"Read(/{path})"


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, False)
    monkeypatch.setenv("HOME", str(w.home))
    monkeypatch.delenv("MOSHPIT_DENY_READ", raising=False)
    w.cfg = {s: tmp_path / "cfg" / s for s in SOURCES}
    w.cfg["default"] = w.home / ".claude"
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


@pytest.mark.parametrize("source,name", TABLE)
def test_the_gate_and_the_read_rules_refuse_each_entry_of_each_config_dir(world, source, name):
    entry = world.cfg[source] / name
    deny = _deny(world)
    assert bash_reads_denied(f"cat {_file(world.cfg[source], name)}", deny, str(world.wt))
    assert _rule(entry) in _rules(deny)


@pytest.mark.parametrize("source", SOURCES)
def test_notes_settings_and_skills_stay_readable(world, source):
    deny = _deny(world)
    for rel in OPEN:
        path = world.cfg[source] / rel
        assert bash_reads_denied(f"cat {path}", deny, str(world.wt)) is None, rel
        assert not [p for p in deny if path == Path(p) or Path(p) in path.parents], rel


@needs_bwrap
@pytest.mark.parametrize("source", SOURCES)
def test_a_bound_config_dir_still_shows_notes_settings_and_skills(world, source):
    cfg = world.cfg[source]
    r = world.run(" ".join(f"cat '{cfg / rel}';" for rel in OPEN), rw=[cfg])
    assert r.output.count("fine-notes") == len(OPEN), f"{r.output} {r.reason}"


@pytest.mark.parametrize("source,name", TABLE)
def test_secret_paths_names_each_entry_of_each_config_dir(world, source, name):
    assert world.cfg[source] / name in sandbox.secret_paths(world.data)


# A sandbox start is slow: one start per config dir and mode reads every entry, and the result is judged entry by entry.

def _cat_each(world, cfg: Path, **bind) -> dict[str, str]:
    """One command in the sandbox that reads every entry of `cfg`: entry name -> what reading it printed."""
    script = "".join(f"printf '\\n== {name}\\n'; cat '{_file(cfg, name)}' 2>&1; " for name in DIRS + FILES)
    r = world.run(f"{script}echo; echo ran", **bind)
    shown = dict(part.split("\n", 1) for part in r.output.split("\n== ")[1:])
    assert list(shown) == DIRS + FILES and r.output.rstrip().endswith("ran"), f"{r.output} {r.reason}"
    return shown


def _leaked(shown: dict[str, str]) -> list[str]:
    return [name for name, printed in shown.items() if SECRET in printed]


@needs_bwrap
@pytest.mark.parametrize("mode", ["ro", "rw"])
@pytest.mark.parametrize("source", SOURCES)
def test_a_bound_config_dir_does_not_show_its_private_entries(world, source, mode):
    cfg = world.cfg[source]
    leaked = _leaked(_cat_each(world, cfg, **{mode: [cfg]}))
    assert not leaked, ", ".join(leaked)  # as the message: a long list is cut in the comparison


def _inner(cfg: Path, name: str) -> Path:
    return _file(cfg, name).parent if name in DIRS else _file(cfg, name)


@needs_bwrap
@pytest.mark.parametrize("source", SOURCES)
def test_a_private_entry_bound_read_only_is_not_shown(world, source):
    cfg = world.cfg[source]
    leaked = _leaked(_cat_each(world, cfg, ro=[_inner(cfg, name) for name in DIRS + FILES]))
    assert not leaked, ", ".join(leaked)


@needs_bwrap
@pytest.mark.parametrize("source", SOURCES)
def test_a_private_entry_is_not_bound_for_writing(world, source):
    # one call per entry: a refused bind refuses the whole command, so together they would hide each other
    cfg = world.cfg[source]
    runs = {name: world.run(f"cat '{_file(cfg, name)}' 2>&1; true", rw=[_inner(cfg, name)]) for name in DIRS + FILES}
    leaked = _leaked({name: run.output for name, run in runs.items()})
    assert not leaked, ", ".join(leaked)
    # refused for the bind, not failed for another reason: then nothing was read and nothing was shown either
    assert {name: run.reason for name, run in runs.items()} == dict.fromkeys(DIRS + FILES, sandbox.BIND_REFUSED)


LINKS = [("default", "projects"), ("seat", "projects"), ("env", "projects"), ("seat", "history.jsonl"),
         ("env", ".credentials.json")]


def _link(world, parent, source, name) -> Path:
    """Replace the entry by a symlink to a place in `parent`; returns the target."""
    entry = world.cfg[source] / name
    target = parent / "elsewhere"
    entry.rename(target)
    entry.symlink_to(target)
    return target


@pytest.mark.parametrize("source,name", LINKS)
def test_the_target_of_a_symlinked_entry_is_refused(world, tmp_path, source, name):
    target = _link(world, tmp_path, source, name)
    deny = _deny(world)
    assert _rule(target) in _rules(deny)
    assert bash_reads_denied(f"cat {target / 'x' / 'y.jsonl' if name in DIRS else target}", deny, str(world.wt))
    assert target in sandbox.secret_paths(world.data)


@needs_bwrap
@pytest.mark.parametrize("where", ["outside", "inside"])
@pytest.mark.parametrize("mode", ["ro", "rw"])
@pytest.mark.parametrize("source,name", LINKS)
def test_a_command_still_runs_when_an_entry_is_a_symlink(world, tmp_path, source, name, mode, where):
    cfg = world.cfg[source]
    _link(world, tmp_path if where == "outside" else cfg, source, name)
    r = world.run(f"echo ran; cat '{_file(cfg, name)}' 2>&1; true", **{mode: [cfg]})
    assert "ran" in r.output and SECRET not in r.output, f"{r.output} {r.reason}"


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


def test_a_home_relative_seat_value_is_read_from_home_and_an_empty_one_is_left_out(world):
    assert world.home / "other" in sandbox.claude_config_dirs(["~/other"])
    assert Path.cwd() not in sandbox.claude_config_dirs([""])


def test_a_run_with_its_own_config_dir_starts_and_is_refused_that_dirs_claude_json(tmp_path, repo, monkeypatch):
    env = Env(tmp_path, repo, monkeypatch)
    cfg = tmp_path / "seat-cfg"
    cfg.mkdir()
    (cfg / ".claude.json").write_text(SECRET)
    (cfg / "daemon").mkdir()
    add_user(env, "u1", "seat one", str(cfg))
    set_owner(env, "u1")
    env.sdk.behavior = finish_behavior()
    tid = env.task()

    async def go():
        await env.mgr.start_run("demo", "A-01", tid)
        await env.until(lambda: env.run("A-01.1")["status"] != "running")

    try:
        asyncio.run(go())
        options = env.client().options
        assert env.run("A-01.1")["status"] != "failed"
        assert options.env["CLAUDE_CONFIG_DIR"] == str(cfg)
        deny = json.loads(options.settings)["permissions"]["deny"]
        assert f"Read(/{cfg}/.claude.json)" in deny and f"Read(/{cfg}/daemon/**)" in deny
    finally:
        env.close()


@needs_bwrap
@pytest.mark.parametrize("mode", ["ro", "rw"])
def test_a_linked_config_dir_beside_its_target_does_not_stop_the_command(world, tmp_path, monkeypatch, mode):
    tree = tmp_path / "tree"
    _fill(tree / "real")
    (tree / "link").symlink_to(tree / "real")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tree / "link"))
    r = world.run(f"echo ran; cat '{tree}/real/history.jsonl' '{tree}/link/projects/x/y.jsonl' 2>&1; true",
                  **{mode: [tree]})
    assert "ran" in r.output and SECRET not in r.output, f"{r.output} {r.reason}"


@needs_bwrap
def test_the_seat_database_is_read_once_per_command(world, monkeypatch):
    calls = []
    real = sandbox._seat_config_dirs
    monkeypatch.setattr(sandbox, "_seat_config_dirs", lambda: calls.append(1) or real())
    assert "ran" in world.run("echo ran").output
    assert len(calls) == 1
