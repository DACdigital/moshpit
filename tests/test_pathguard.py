"""The one path check behind the folder dialog and project registration."""

import os
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from moshpit.api import create_app
from moshpit import pathguard
from moshpit.pathguard import FsError, allowed_roots

NO_DB = Path("/nonexistent-moshpit-test/db/moshpit.db")  # a db whose folder is nowhere near these tests


def check_dir(raw, data, **kw):
    return pathguard.check_dir(raw, data, db_path=NO_DB, **kw)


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
    cfg = tmp_path / "cfg" / "cfg.yaml"  # its own folder: the config folder is denied with everything below it
    cfg.parent.mkdir()
    cfg.write_text(yaml.safe_dump({"fs": {"roots": [str(home)]}}))
    monkeypatch.setenv("MOSHPIT_CONFIG", str(cfg))
    return home, outside, data


def code(raw, data, **kw):
    with pytest.raises(FsError) as e:
        check_dir(raw, data, **kw)
    return e.value.code


def test_inside_root_ok_and_ordinary_subfolders(env):
    home, _, data = env
    assert check_dir(str(home / "work/proj"), data) == home / "work/proj"
    assert check_dir(str(home / "work"), data) == home / "work"


def test_a_folder_that_contains_a_denied_dir_is_refused(env):
    """Home holds ~/.ssh and ~/.config: an agent working over home would work over them."""
    home, _, data = env
    assert code(str(home), data) == "PATH_DENIED"
    assert code(str(home), data, must_exist=False) == "PATH_DENIED"
    (home / "ws").mkdir()
    data2 = home / "ws" / "mydata"
    data2.mkdir()
    assert code(str(home / "ws"), data2) == "PATH_DENIED"  # contains the data dir
    assert code(str(home / "ws" / "mydata"), data2) == "PATH_DENIED"


def test_a_symlink_to_a_folder_that_contains_a_denied_dir_is_refused(env):
    home, _, data = env
    (home / "up").symlink_to(home)
    assert code(str(home / "up"), data) == "PATH_DENIED"


def _cfg(env_tmp, monkeypatch, text):
    cfg = env_tmp / "cfg" / "bad.yaml"
    cfg.write_text(text)
    monkeypatch.setenv("MOSHPIT_CONFIG", str(cfg))


@pytest.mark.parametrize("text", [
    "fs:\n  roots: 5\n",
    "fs:\n  roots: []\n",
    "fs:\n  roots: ['rel/dir']\n",
    "fs:\n  roots: ['/definitely/not/here/xyz']\n",
    "fs:\n  roots: '/some/string'\n",
    "fs:\n  roots: [1, 2]\n",
    "fs: [unclosed\n  roots: {\n",
    "fs:\n  roots: ~\n",
])
def test_invalid_fs_roots_fail_closed_and_name_the_key(env, tmp_path, monkeypatch, text):
    home, _, data = env
    (home / "work").mkdir(exist_ok=True)
    _cfg(tmp_path, monkeypatch, text)
    with pytest.raises(FsError) as e:
        check_dir(str(home / "work"), data)
    assert e.value.code == "FS_ROOTS_INVALID" and "fs.roots" in e.value.message
    with pytest.raises(FsError):
        allowed_roots()


@pytest.mark.parametrize("text", ["fs: 5\n", "fs: [a]\n", "fs: x\n", "fs: true\n", "fs: 1.5\n"])
def test_an_fs_value_that_is_not_a_mapping_fails_closed_and_names_fs(env, tmp_path, monkeypatch, text):
    home, _, data = env
    (home / "work").mkdir(exist_ok=True)
    _cfg(tmp_path, monkeypatch, text)
    with pytest.raises(FsError) as e:
        check_dir(str(home / "work"), data)
    assert e.value.code == "FS_ROOTS_INVALID" and "`fs`" in e.value.message


@pytest.mark.parametrize("text", ["fs:\n", "fs: {}\n", "fs: ~\n"])
def test_a_null_or_empty_fs_still_means_home(env, tmp_path, monkeypatch, text):
    home, _, data = env
    (home / "work").mkdir(exist_ok=True)
    _cfg(tmp_path, monkeypatch, text)
    assert check_dir(str(home / "work"), data) == home / "work"


def test_one_bad_entry_among_good_ones_fails_closed(env, tmp_path, monkeypatch):
    home, _, data = env
    _cfg(tmp_path, monkeypatch, yaml.safe_dump({"fs": {"roots": [str(home), "rel"]}}))
    assert code(str(home / "work"), data) == "FS_ROOTS_INVALID"


def test_missing_key_or_missing_file_still_means_home(env, tmp_path, monkeypatch):
    home, _, data = env
    _cfg(tmp_path, monkeypatch, "hygiene:\n  no_ai_attribution: true\n")
    assert check_dir(str(home / "work"), data) == home / "work"
    monkeypatch.setenv("MOSHPIT_CONFIG", str(tmp_path / "cfg" / "nope.yaml"))
    assert check_dir(str(home / "work"), data) == home / "work"


def test_registration_refuses_on_invalid_roots_and_writes_nothing(env, tmp_path, monkeypatch):
    home, _, _ = env
    _cfg(tmp_path, monkeypatch, "fs:\n  roots: []\n")
    app = create_app(tmp_path / "db" / "api.db")
    with TestClient(app) as c:
        r = c.post("/v1/projects", json={"name": "Demo", "repo_path": str(home / "work" / "n"), "create_repo": True})
        assert r.status_code >= 400 and r.json()["error"]["code"] == "FS_ROOTS_INVALID", r.text
        assert "fs.roots" in r.json()["error"]["message"]
    assert not (home / "work" / "n").exists()


@pytest.mark.parametrize("raw", ["/a\nb", "/a\rb", "/a\tb", "/a\x1bb", "/a\x7fb", "/a\x85b"])
def test_control_characters_are_invalid(env, raw):
    assert code(raw, env[2], must_exist=False) == "PATH_INVALID"


def test_a_lone_surrogate_is_a_plain_refusal(env):
    home, _, data = env
    assert code(str(home / "work") + "/\udcff", data, must_exist=False) == "PATH_INVALID"


def test_a_symlink_loop_is_a_plain_refusal(env):
    home, _, data = env
    (home / "work" / "a").symlink_to(home / "work" / "b")
    (home / "work" / "b").symlink_to(home / "work" / "a")
    assert code(str(home / "work" / "a"), data, must_exist=False) == "PATH_INVALID"
    assert code(str(home / "work" / "a"), data) == "PATH_INVALID"


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_a_folder_that_cannot_be_read_is_a_plain_refusal(env):
    home, _, data = env
    locked = home / "work" / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        for must_exist in (True, False):
            with pytest.raises(FsError) as e:
                check_dir(str(locked / "inner"), data, must_exist=must_exist)
            assert e.value.status in (400, 403) and e.value.code.startswith("PATH_")
    finally:
        locked.chmod(0o700)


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
    monkeypatch.setenv("MOSHPIT_CONFIG", str(tmp_path / "cfg" / "missing.yaml"))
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


@pytest.mark.parametrize("sub", [".aws", ".azure", ".kube", ".gnupg"])
def test_a_private_home_folder_and_below_is_denied(env, sub):
    home, _, data = env
    (home / sub / "p").mkdir(parents=True)
    assert code(str(home / sub), data) == "PATH_DENIED"
    assert code(str(home / sub / "p"), data) == "PATH_DENIED"
    assert code(str(home / sub / "new"), data, must_exist=False) == "PATH_DENIED"


def test_a_dotfiles_repo_linked_from_home_is_still_a_project_folder(env):
    """Only the private folder in it is denied, not the repo that holds it."""
    home, _, data = env
    dotfiles = home / "dotfiles"
    (dotfiles / "aws").mkdir(parents=True)
    (dotfiles / "npmrc").write_text("x")
    (home / ".aws").symlink_to(dotfiles / "aws")
    (home / ".npmrc").symlink_to(dotfiles / "npmrc")
    assert check_dir(str(dotfiles), data) == dotfiles
    assert code(str(dotfiles / "aws"), data) == "PATH_DENIED"
    assert code(str(home / ".aws"), data) == "PATH_DENIED"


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
    app = create_app(tmp_path / "db" / "api.db")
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
