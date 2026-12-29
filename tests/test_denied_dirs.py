"""One denied-folder set for every way to register a project: REST, MCP and `moshpit init`.

The table is the closing test of that class: each row is a folder, each column an entry point. A new denied folder is
one more entry in `pathguard.denied_dirs` or `sandbox.HIDDEN_IN_HOME` and one more row here.
"""

import types

import pytest
import yaml
from fastapi.testclient import TestClient

from moshpit import pathguard
from moshpit.api import create_app
from moshpit.cli import main
from tests.conftest import run_git
from tests.test_control_mcp import Mcp

# name -> (path under home, {entry point: expected}). "ok" = registered; else the refusal code.
# The db folder, the config folder and the data dir are denied as themselves, with everything below them, and as
# anything that holds them (the old CLI already refused a repo below the db folder).
ALL = ("rest", "mcp", "cli")
ROWS = {
    "db folder": ("w1/dbs", dict.fromkeys(ALL, "PATH_DENIED")),
    "a child of the db folder": ("w1/dbs/p", dict.fromkeys(ALL, "PATH_DENIED")),
    "a deep child of the db folder": ("w1/dbs/p/q", dict.fromkeys(ALL, "PATH_DENIED")),
    "a folder that holds the db folder": ("w1", dict.fromkeys(ALL, "PATH_DENIED")),
    "config folder": ("w2/cfgs", dict.fromkeys(ALL, "PATH_DENIED")),
    "a child of the config folder": ("w2/cfgs/p", dict.fromkeys(ALL, "PATH_DENIED")),
    "a deep child of the config folder": ("w2/cfgs/p/q", dict.fromkeys(ALL, "PATH_DENIED")),
    "a folder that holds the config folder": ("w2", dict.fromkeys(ALL, "PATH_DENIED")),
    "data dir": ("w3/datas", {"rest": "PATH_DENIED", "mcp": "PATH_DENIED", "cli": "ok"}),  # the CLI has no other data dir than ~/.moshpit
    "a child of the data dir": ("w3/datas/p", {"rest": "PATH_DENIED", "mcp": "PATH_DENIED", "cli": "ok"}),
    "a folder that holds the data dir": ("w3", {"rest": "PATH_DENIED", "mcp": "PATH_DENIED", "cli": "ok"}),
    "~/.moshpit": (".moshpit", dict.fromkeys(ALL, "PATH_DENIED")),
    "a child of ~/.moshpit": (".moshpit/p", dict.fromkeys(ALL, "PATH_DENIED")),
    "~/.ssh": (".ssh", dict.fromkeys(ALL, "PATH_DENIED")),
    "~/.aws": (".aws", dict.fromkeys(ALL, "PATH_DENIED")),
    "a child of ~/.gnupg": (".gnupg/p", dict.fromkeys(ALL, "PATH_DENIED")),
    "a normal project folder": ("proj", dict.fromkeys(ALL, "ok")),
}


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = tmp_path / "home"
    for d in ("w1/dbs", "w2/cfgs", "w3/datas", ".moshpit", ".ssh", ".config"):
        (home / d).mkdir(parents=True)
    cfg = home / "w2" / "cfgs" / "config.yaml"
    cfg.write_text(yaml.safe_dump({"fs": {"roots": [str(home)]}}))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MOSHPIT_CONFIG", str(cfg))
    monkeypatch.setenv("MOSHPIT_DB", str(home / "w1" / "dbs" / "moshpit.db"))
    return home


def _rest(client, path):
    r = client.post("/v1/projects", json={"name": "P", "repo_path": path, "create_repo": True})
    return "ok" if r.status_code == 201 else r.json()["error"]["code"]


def _mcp(client, path):
    err, data = Mcp(types.SimpleNamespace(c=client)).call("create_project", name="P", repo_path=path, create_repo=True)
    if not err:
        return "ok"
    return next((c for c in ("PATH_DENIED", "PATH_OUTSIDE_ROOTS", "PATH_INVALID") if c in data), data)


def _cli(path, capsys):
    rc = main(["init", path, "--name", "P"])
    return "ok" if rc == 0 else capsys.readouterr().err


@pytest.mark.parametrize("entry", ALL)
@pytest.mark.parametrize("row", list(ROWS))
def test_every_entry_point_denies_the_same_folders(world, monkeypatch, capsys, entry, row):
    sub, expected = ROWS[row]
    path = world / sub
    want = expected[entry]
    path.mkdir(parents=True, exist_ok=True)
    if want == "ok" and entry == "cli":  # init wants a git repo
        run_git(path, "init", "-q", "-b", "main")
        (path / "README.md").write_text("hello\n")
        run_git(path, "add", ".")
        run_git(path, "commit", "-q", "-m", "init")
    if entry == "cli":
        got = _cli(str(path), capsys)
        assert (got == "ok") if want == "ok" else (want in got), got
        return
    app = create_app(world / "w1" / "dbs" / "moshpit.db")
    app.state.runs.data_dir = world / "w3" / "datas"  # a data dir that is not ~/.moshpit
    with TestClient(app, base_url="http://localhost:8765") as client:
        got = (_rest if entry == "rest" else _mcp)(client, str(path))
    assert got == want, got


def test_denied_dirs_is_built_from_the_real_locations(world):
    got = pathguard.denied_dirs(world / "w1" / "dbs" / "moshpit.db", world / "w3" / "datas")
    paths = set(got)
    assert {world / "w1" / "dbs", world / "w2" / "cfgs", world / "w3" / "datas", world / ".ssh", world / ".moshpit",
            world / ".config"} <= paths


def test_denied_dirs_follows_symlinks(world, tmp_path):
    (tmp_path / "real").mkdir()
    (world / "link").symlink_to(tmp_path / "real")
    got = pathguard.denied_dirs(world / "link" / "moshpit.db", None)
    assert tmp_path / "real" in got
