"""Prove that the repo import contracts catch a violation on a copy of the real package."""

import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LINT_IMPORTS = str(Path(sys.executable).parent / "lint-imports")


def _lint(tmp_path: Path, injection: str | None) -> subprocess.CompletedProcess[str]:
    shutil.copytree(
        REPO / "src" / "moshpit",
        tmp_path / "moshpit",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copy(REPO / "pyproject.toml", tmp_path / "pyproject.toml")
    if injection:
        with (tmp_path / "moshpit" / "integrations" / "config.py").open("a") as f:
            f.write(f"\n{injection}\n")
    return subprocess.run(
        [LINT_IMPORTS],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={"PYTHONPATH": str(tmp_path), "PATH": str(Path(sys.executable).parent)},
    )


def test_copy_of_package_passes(tmp_path):
    result = _lint(tmp_path, None)
    assert result.returncode == 0, result.stdout


def test_integrations_importing_runs_fails(tmp_path):
    result = _lint(tmp_path, "from moshpit.runs import manager  # noqa: F401")
    assert result.returncode != 0
    assert "BROKEN" in result.stdout
