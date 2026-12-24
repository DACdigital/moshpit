"""The latest git suite is left out only when the latest git is known to be the one the pytest job ran on."""

import gzip
import http.client
import io
import urllib.error

import pytest

from tools import git_latest

INDEX = ("Package: git-doc\nVersion: 1:9.9.9-0ppa1\n\n"
         "Package: git\nVersion: 1:2.56.1-0ppa1~ubuntu24.04.1\nDescription: fast\n Package: not a field\n\n")


@pytest.mark.parametrize(("index", "version"), [
    (INDEX, "2.56.1"), ("Package: git\nVersion: 2.60.0-1\n", "2.60.0"), ("", None), ("Package: git-doc\n", None),
    ("Package: git\nVersion: 1:2.60.0~rc1-1\n", None), ("Package: git\n", None)])
def test_the_ppa_version_is_that_of_the_package_git(index, version):
    assert git_latest.ppa_version(index) == version


@pytest.mark.parametrize(("ppa", "runner", "suite"), [
    ("2.56.1", ["2.56.1", "2.56.1"], "false"), ("2.56.2", ["2.56.1", "2.56.1"], "false"),
    ("2.57.0", ["2.56.1", "2.56.1"], "true"), ("3.56.1", ["2.56.1", "2.56.1"], "true"),
    ("2.56.1", ["2.56.1", "2.55.0"], "true"), ("2.56.1", ["2.56.1", None], "true"),
    (None, ["2.56.1", "2.56.1"], "true")])
def test_the_suite_runs_unless_both_gits_of_the_runner_are_the_latest(tmp_path, monkeypatch, ppa, runner, suite):
    monkeypatch.setattr(git_latest, "read_ppa", lambda: ppa)
    monkeypatch.setattr(git_latest, "runner_versions", lambda: runner)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "out"))

    assert git_latest.main(["decide"]) == 0

    assert (tmp_path / "out").read_text() == f"latest_suite={suite}\nlatest_version={ppa or ''}\n"


@pytest.mark.parametrize(("answer", "version"), [
    (gzip.compress(INDEX.encode()), "2.56.1"), (b"not gzip", None), (gzip.compress(INDEX.encode())[:20], None),
    (gzip.compress(b"\xff\xfe"), None), (urllib.error.URLError("down"), None), (TimeoutError(), None),
    (gzip.compress(INDEX.encode())[:10] + b"\xff" * 20, None), (http.client.IncompleteRead(b""), None)],
    ids=["index", "not gzip", "cut short", "not text", "unreachable", "timeout", "damaged", "short answer"])
def test_an_index_that_cannot_be_read_gives_no_version(monkeypatch, answer, version):
    def urlopen(url, timeout):
        assert url == git_latest.PACKAGES and timeout
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(answer)

    monkeypatch.setattr(git_latest.urllib.request, "urlopen", urlopen)

    assert git_latest.read_ppa() == version


def test_a_git_that_does_not_start_has_no_version(monkeypatch):
    monkeypatch.setattr(git_latest, "GITS", ("git", "/no/such/git"))

    first, second = git_latest.runner_versions()

    assert first is not None and second is None


@pytest.mark.parametrize(("second", "version", "ok"), [
    ("git version 2.56.1\ngit version 2.56.0\n", "2.56.1", True), ("git version 2.55.1\n", "2.56.1", False),
    ("git version 2.56.1\ngit version 2.43.0\n", "2.56.1", False), ("", "2.56.1", False),
    ("no git here\n", "2.56.1", False), (None, "2.56.1", False), (b"\xff", "2.56.1", False),
    ("git version 2.56.1\n", "", False)],
    ids=["same", "older", "one of two older", "empty", "not a version", "missing", "not text", "no latest"])
def test_the_gate_relies_on_the_pytest_parts_only_when_each_printed_the_latest_git(
        tmp_path, monkeypatch, capsys, second, version, ok):
    (tmp_path / "1.txt").write_text("git version 2.56.1\n")
    if second is not None:
        (tmp_path / "2.txt").write_bytes(second if isinstance(second, bytes) else second.encode())
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))

    status = git_latest.main(["same", "--version", version, str(tmp_path / "1.txt"), str(tmp_path / "2.txt")])

    assert (status == 0) is ok
    assert (tmp_path / "summary").exists() is ok
    if ok:
        # the git that ran is named, not only the one it was compared with
        assert (tmp_path / "summary").read_text() == (
            "relied on the pytest job: git 2.56.0, 2.56.1 (latest stable 2.56.1)\n")
