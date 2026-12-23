"""The dependency install takes nothing from the repository's own uv config: an agent can write those files, and the PO
approved one package from the registry, not a source the repo names. Real uv, offline; the runner is replaced because
the sandbox has no network mode yet, and it names a local folder as the registry."""

import asyncio
import os
import subprocess
import zipfile

import pytest

from moshpit import sandbox
from moshpit.flow import deps

TOOL_UV = "[tool.uv]\n"
PROJECT = '[project]\nname = "a"\nversion = "1"\n'


def _wheel(folder, origin):
    folder.mkdir()
    path = folder / "demo_pkg-1.0-py3-none-any.whl"
    info = "demo_pkg-1.0.dist-info"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("demo_pkg.py", f"ORIGIN = '{origin}'\n")
        z.writestr(f"{info}/METADATA", "Metadata-Version: 2.1\nName: demo-pkg\nVersion: 1.0\n")
        z.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\nGenerator: t\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        z.writestr(f"{info}/RECORD", "")
    return path


@pytest.fixture
def env(tmp_path):
    return {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "UV_OFFLINE": "1",
            "UV_CACHE_DIR": str(tmp_path / "cache"), "UV_FIND_LINKS": str(tmp_path / "registry")}


@pytest.fixture
def repo(tmp_path, monkeypatch, env):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(PROJECT)  # without one uv walks up and may read another project's config
    _wheel(repo / "wheels", "repo")
    _wheel(tmp_path / "registry", "registry")

    def run(cmd, *, cwd, timeout, **_):
        r = subprocess.run(cmd, cwd=cwd, env=env, timeout=timeout, capture_output=True, text=True)
        return sandbox.RunResult(r.returncode, r.stdout, r.stderr)

    monkeypatch.setattr(sandbox, "network_refusal", lambda: None)
    monkeypatch.setattr(sandbox, "run_project_command", run)
    return repo


@pytest.mark.parametrize("name, head", [("uv.toml", ""), ("pyproject.toml", PROJECT + TOOL_UV)])
def test_repo_uv_config_does_not_replace_the_approved_package(repo, name, head):
    wheel = (repo / "wheels" / "demo_pkg-1.0-py3-none-any.whl").as_uri()
    (repo / name).write_text(head + f'override-dependencies = ["demo-pkg @ {wheel}"]\n')
    ok, out = asyncio.run(deps.install(str(repo), "demo-pkg", "1.0"))
    assert ok, out
    [installed] = (repo / ".venv").glob("lib/python*/site-packages/demo_pkg.py")
    assert installed.read_text() == "ORIGIN = 'registry'\n"


@pytest.mark.parametrize("name, head", [("uv.toml", ""), ("pyproject.toml", PROJECT + TOOL_UV)])
def test_repo_uv_config_does_not_add_a_package_source(repo, env, name, head):
    del env["UV_FIND_LINKS"]  # it would win over the repo's own find-links; without it only the repo has the package
    (repo / name).write_text(head + 'no-index = true\nfind-links = ["./wheels"]\n')
    ok, out = asyncio.run(deps.install(str(repo), "demo-pkg", "1.0"))
    assert not ok and "demo-pkg" in out
    assert not list((repo / ".venv").glob("lib/python*/site-packages/demo_pkg.py"))


def test_repo_python_version_file_does_not_run_a_repo_program(repo):
    ran, fake = repo / "ran.txt", repo / "fakepython"
    fake.write_text(f'#!/bin/sh\necho ran >> "{ran}"\nexec python3 "$@"\n')
    fake.chmod(0o755)
    (repo / ".python-version").write_text(f"{fake}\n")
    ok, out = asyncio.run(deps.install(str(repo), "demo-pkg", "1.0"))
    assert ok, out
    assert not ran.exists()


@pytest.mark.parametrize("path", ["uv.toml", "web/uv.toml", "setup.py", "setup.cfg", "pylock.toml"])
def test_python_dependency_files_are_recognised(path):
    assert deps.is_dep_file(path)
