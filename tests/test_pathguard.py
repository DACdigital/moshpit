"""The one path check behind the folder dialog and project registration."""

import os

import pytest
import yaml
from fastapi.testclient import TestClient

from moshpit.api import create_app
from moshpit.pathguard import FsError, check_dir


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    for d in (".ssh", ".config/app", ".moshpit", "work/proj"):
        (home / d).mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("HOME", str(home))
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text(yaml.safe_dump({"fs": {"roots": [str(home)]}}))
    monkeypatch.setenv("MOSHPIT_CONFIG", str(cfg))
    return home, outside, data


def code(raw, data, **kw):
    with pytest.raises(FsError) as e:
        check_dir(raw, data, **kw)
    return e.value.code


def test_inside_root_ok_and_root_itself(env):
    home, _, data = env
    assert check_dir(str(home / "work/proj"), data) == home / "work/proj"
    assert check_dir(str(home), data) == home


def test_test_config_roots_are_the_temp_area_only(tmp_path):
    """The conftest config never widens to the real home or /: a real-home path is refused under it."""
    from pathlib import Path

    from moshpit import userconfig
    from moshpit.pathguard import allowed_roots

    assert allowed_roots() == [tmp_path.parent.resolve()]
    assert Path("/") not in allowed_roots() and Path.home() not in allowed_roots()
    assert userconfig.fs_roots() == [str(tmp_path.parent)]
    assert code(str(Path.home()), tmp_path / "data") == "PATH_OUTSIDE_ROOTS"
    assert code(str(Path.home() / "projects"), tmp_path / "data", must_exist=False) == "PATH_OUTSIDE_ROOTS"
    assert code("/etc", tmp_path / "data") == "PATH_OUTSIDE_ROOTS"


def test_default_root_is_home(env, monkeypatch, tmp_path):
    home, outside, data = env
    monkeypatch.setenv("MOSHPIT_CONFIG", str(tmp_path / "missing.yaml"))
    assert check_dir(str(home / "work"), data) == home / "work"
    assert code(str(outside), data) == "PATH_OUTSIDE_ROOTS"


@pytest.mark.parametrize("raw", ["", "work", "~/work", "./work", "a\0b"])
def test_relative_empty_and_nul_are_invalid(env, raw):
    assert code(raw, env[2]) == "PATH_INVALID"


def test_dotdot_is_invalid_even_if_it_stays_inside(env):
    home, _, data = env
    assert code(f"{home}/work/../work", data) == "PATH_INVALID"
    assert code(f"{home}/..", data) == "PATH_INVALID"


def test_outside_and_prefix_trick(env, tmp_path):
    home, outside, data = env
    assert code(str(outside), data) == "PATH_OUTSIDE_ROOTS"
    twin = tmp_path / "home2"  # string prefix of nothing: /x/home is a prefix of /x/home2
    twin.mkdir()
    assert code(str(twin), data) == "PATH_OUTSIDE_ROOTS"


def test_symlink_escape_is_refused(env):
    home, outside, data = env
    (home / "link").symlink_to(outside)
    assert code(str(home / "link"), data) == "PATH_OUTSIDE_ROOTS"
    assert code(str(home / "link" / "x"), data, must_exist=False) == "PATH_OUTSIDE_ROOTS"


def test_symlink_inside_root_resolves(env):
    home, _, data = env
    (home / "alias").symlink_to(home / "work")
    assert check_dir(str(home / "alias"), data) == home / "work"


@pytest.mark.parametrize("sub", [".ssh", ".config", ".moshpit", ".ssh/deep/er", ".config/app"])
def test_denied_dirs_and_below(env, sub):
    home, _, data = env
    target = home / sub
    target.mkdir(parents=True, exist_ok=True)
    assert code(str(target), data) == "PATH_DENIED"
    assert code(str(target / "new"), data, must_exist=False) == "PATH_DENIED"


def test_symlink_into_denied_is_denied(env):
    home, _, data = env
    (home / "sneaky").symlink_to(home / ".ssh")
    assert code(str(home / "sneaky"), data) == "PATH_DENIED"


def test_data_dir_is_denied_wherever_it_is(env, tmp_path, monkeypatch):
    home, _, _ = env
    data = home / "work" / "mydata"
    (data / "runs").mkdir(parents=True)
    assert code(str(data), data) == "PATH_DENIED"
    assert code(str(data / "runs"), data) == "PATH_DENIED"


def test_not_a_directory_and_missing(env):
    home, _, data = env
    f = home / "work" / "file.txt"
    f.write_text("x")
    assert code(str(f), data) == "PATH_NOT_A_DIRECTORY"
    assert code(str(f), data, must_exist=False) == "PATH_NOT_A_DIRECTORY"
    assert code(str(home / "work" / "nope"), data) == "PATH_NOT_FOUND"
    assert check_dir(str(home / "work" / "nope"), data, must_exist=False) == home / "work" / "nope"


def test_registration_applies_the_same_checks(env, tmp_path):
    home, outside, data = env
    (home / "link").symlink_to(outside)
    app = create_app(tmp_path / "api.db")
    with TestClient(app) as c:
        def post(path, **kw):
            return c.post("/v1/projects", json={"name": "Demo", "repo_path": path, "create_repo": True, **kw})

        for path, want in [(str(outside / "r"), "PATH_OUTSIDE_ROOTS"),
                           (str(home / "link" / "r"), "PATH_OUTSIDE_ROOTS"),
                           (str(home / ".ssh" / "r"), "PATH_DENIED"),
                           (str(home / ".moshpit"), "PATH_DENIED"),
                           (f"{home}/work/../work/r", "PATH_INVALID"),
                           ("relative/r", "PATH_INVALID")]:
            r = post(path)
            assert r.status_code in (400, 403), (path, r.text)
            assert r.json()["error"]["code"] == want, (path, r.text)
        assert not (outside / "r").exists() and not (home / ".ssh" / "r").exists()
        r = post(str(home / "work" / "fresh"))
        assert r.status_code == 201, r.text
        assert os.path.isdir(home / "work" / "fresh" / ".git")
