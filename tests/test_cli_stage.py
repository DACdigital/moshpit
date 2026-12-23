"""The CLI wrapper runs from a staged copy: mode 0500 in a 0700 dir of the data dir, checked before every exec.

git checks the packaged cli_env.sh out 0775 under umask 002, so the packaged file's own mode is never trusted or
required. The staged copy is what the SDK executes; it is compared with the hash recorded at install."""

import hashlib
import os
import stat
from pathlib import Path

import pytest

from moshpit.workers import claude

BODY = b"#!/bin/sh\nexit 0\n"


@pytest.fixture
def pkg(tmp_path, monkeypatch):
    """A stand-in package dir with its own cli_env.sh; the test sets the modes itself."""
    d = tmp_path / "package"
    d.mkdir()
    src = d / "cli_env.sh"
    src.write_bytes(BODY)
    src.chmod(0o775)  # what a checkout under umask 002 gives
    monkeypatch.setattr(claude, "PACKAGE_DIR", d, raising=False)
    monkeypatch.setattr(claude, "WRAPPER", src, raising=False)
    monkeypatch.setattr(claude, "_staged", None, raising=False)
    return d


@pytest.fixture
def data(tmp_path):
    return tmp_path / "data"


def staged_path(data: Path) -> Path:
    return Path(claude.stage_wrapper(data))


def test_a_group_writable_source_still_stages_and_starts(pkg, data):
    path = staged_path(data)
    assert path.read_bytes() == BODY and path.name == "cli_env.sh"
    assert stat.S_IMODE(path.lstat().st_mode) == 0o500
    assert stat.S_IMODE(path.parent.lstat().st_mode) == 0o700
    assert path.lstat().st_uid == os.getuid() and path.parent.lstat().st_uid == os.getuid()
    assert claude.cli_wrapper() == str(path)  # the check before an exec passes


def test_the_sdk_cli_path_is_the_staged_copy(pkg, data, monkeypatch):
    path = staged_path(data)
    monkeypatch.setattr(claude, "resolve_cli", lambda: "/FAKE/claude")
    cli_path, env = claude.cli_launch({"PATH": "/usr/bin"})
    assert cli_path == str(path) and env["MOSHPIT_CHILD_CLI"] == "/FAKE/claude"


def test_the_recorded_hash_is_that_of_the_installed_file(pkg, data):
    staged_path(data)
    assert claude._staged["sha256"] == hashlib.sha256(BODY).hexdigest()


def test_staging_twice_replaces_the_old_copy(pkg, data):
    first = staged_path(data)
    assert staged_path(data) == first
    assert first.read_bytes() == BODY


def test_a_tampered_copy_is_refused_by_its_hash(pkg, data):
    path = staged_path(data)
    path.chmod(0o700)
    path.write_bytes(b"#!/bin/sh\necho owned\n")
    path.chmod(0o500)
    with pytest.raises(RuntimeError, match="hash"):
        claude.cli_wrapper()


def test_a_copy_with_the_wrong_mode_is_refused(pkg, data):
    path = staged_path(data)
    path.chmod(0o700)  # same bytes, but the owner could write it
    with pytest.raises(RuntimeError, match="mode"):
        claude.cli_wrapper()


def test_a_directory_in_place_of_the_copy_is_refused_by_name_without_a_path(pkg, data):
    path = staged_path(data)
    path.unlink()
    path.mkdir()
    with pytest.raises(RuntimeError, match="not a regular file") as e:
        claude.stage_wrapper(data)
    assert str(data) not in str(e.value) and not isinstance(e.value, FileExistsError)


@pytest.mark.timeout(10)  # an open that waits for a writer of the pipe never returns
def test_a_named_pipe_in_place_of_the_copy_is_refused_without_waiting(pkg, data):
    path = staged_path(data)
    path.unlink()
    os.mkfifo(path, 0o500)
    with pytest.raises(RuntimeError, match="not a regular file"):
        claude.cli_wrapper()


def test_another_server_creating_the_target_meanwhile_does_not_break_staging(pkg, data, monkeypatch):
    """A second server on the same data dir may create the target between our removal and our create."""
    staged_path(data)
    target = data / "cli" / "cli_env.sh"
    real_open, real_rename, raced = os.open, os.rename, []

    def racer():
        target.unlink(missing_ok=True)
        os.close(real_open(target, os.O_WRONLY | os.O_CREAT, 0o600))

    def racing_open(path, flags, mode=0o777, **kw):
        if Path(path) == target and flags & os.O_EXCL and not raced:  # a create of the target by name
            raced.append(1)
            racer()
        return real_open(path, flags, mode, **kw)

    def racing_rename(src, dst, **kw):  # the other server lands its copy just before ours
        if Path(dst) == target and len(raced) < 2:
            raced.append(2)
            racer()
        return real_rename(src, dst, **kw)

    monkeypatch.setattr(os, "open", racing_open)
    monkeypatch.setattr(os, "rename", racing_rename)
    assert Path(claude.stage_wrapper(data)) == target
    assert target.read_bytes() == BODY and stat.S_IMODE(target.stat().st_mode) == 0o500
    claude.cli_wrapper()


def test_staging_leaves_no_temp_file_behind(pkg, data):
    staged_path(data)
    staged_path(data)
    assert sorted(p.name for p in (data / "cli").iterdir()) == ["cli_env.sh"]


def test_a_symlink_in_place_of_the_copy_is_refused(pkg, data):
    path = staged_path(data)
    path.unlink()
    path.symlink_to(pkg / "cli_env.sh")  # the same bytes behind a link
    with pytest.raises(RuntimeError, match="symlink"):
        claude.cli_wrapper()


def test_a_missing_copy_is_refused(pkg, data):
    staged_path(data).unlink()
    with pytest.raises(RuntimeError, match="missing"):
        claude.cli_wrapper()


def test_a_dir_of_another_owner_is_refused(pkg, data, monkeypatch):
    staged_path(data)
    monkeypatch.setattr(claude, "_uid", lambda: os.getuid() + 1, raising=False)  # a fake st_uid mismatch
    with pytest.raises(RuntimeError, match="not owned"):
        claude.cli_wrapper()


def test_a_dir_that_exists_with_the_wrong_mode_is_refused(pkg, data):
    (data / "cli").mkdir(parents=True, mode=0o755)
    (data / "cli").chmod(0o755)
    with pytest.raises(RuntimeError, match="mode"):
        claude.stage_wrapper(data)


def test_a_dir_that_is_a_symlink_is_refused(pkg, data, tmp_path):
    data.mkdir()
    other = tmp_path / "elsewhere"
    other.mkdir(mode=0o700)
    (data / "cli").symlink_to(other)
    with pytest.raises(RuntimeError, match="symlink"):
        claude.stage_wrapper(data)


def test_a_dir_of_another_owner_is_refused_at_staging(pkg, data, monkeypatch):
    (data / "cli").mkdir(parents=True, mode=0o700)
    monkeypatch.setattr(claude, "_uid", lambda: os.getuid() + 1, raising=False)
    with pytest.raises(RuntimeError, match="not owned"):
        claude.stage_wrapper(data)


def test_a_symlinked_source_is_refused(pkg, data, tmp_path):
    real = tmp_path / "real.sh"
    real.write_bytes(BODY)
    (pkg / "cli_env.sh").unlink()
    (pkg / "cli_env.sh").symlink_to(real)
    with pytest.raises(RuntimeError, match="symlink"):
        claude.stage_wrapper(data)


def test_a_source_outside_the_package_is_refused(pkg, data, tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere.sh"
    elsewhere.write_bytes(BODY)
    monkeypatch.setattr(claude, "WRAPPER", elsewhere)
    with pytest.raises(RuntimeError, match="package"):
        claude.stage_wrapper(data)


def test_a_launch_before_any_staging_stages_first(pkg, data, monkeypatch):
    monkeypatch.setenv("MOSHPIT_DB", str(data / "moshpit.db"))
    monkeypatch.setattr(claude, "resolve_cli", lambda: "/FAKE/claude")
    cli_path, _ = claude.cli_launch({"PATH": "/usr/bin"})
    assert Path(cli_path).parent == data / "cli"


def test_the_real_packaged_wrapper_stages_whatever_its_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(claude, "_staged", None, raising=False)
    path = Path(claude.stage_wrapper(tmp_path / "data"))
    assert path.read_bytes() == claude.WRAPPER.read_bytes()


def test_the_server_stages_the_wrapper_at_startup(tmp_path, monkeypatch):
    from moshpit.api import create_app

    monkeypatch.setattr(claude, "_staged", None, raising=False)
    monkeypatch.setenv("MOSHPIT_DB", str(tmp_path / "d" / "moshpit.db"))
    create_app(tmp_path / "d" / "moshpit.db")
    assert claude._staged is not None and Path(claude._staged["path"]).is_file()
