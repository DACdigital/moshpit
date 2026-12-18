"""Prove that lint-imports catches a forbidden import, and that the real contracts hold."""

import subprocess
import sys
from pathlib import Path

LINT_IMPORTS = str(Path(sys.executable).parent / "lint-imports")
REPO = Path(__file__).resolve().parent.parent

CONFIG = """[importlinter]
root_package = toypkg

[importlinter:contract:leaf]
name = leaf must not import core
type = forbidden
source_modules = toypkg.leaf
forbidden_modules = toypkg.core
"""


def _toy(tmp_path: Path, leaf_source: str) -> subprocess.CompletedProcess[str]:
    pkg = tmp_path / "toypkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "core.py").write_text("VALUE = 1\n")
    (pkg / "leaf.py").write_text(leaf_source)
    (tmp_path / "setup.ini").write_text(CONFIG)
    return subprocess.run(
        [LINT_IMPORTS, "--config", "setup.ini"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )


def test_forbidden_import_fails(tmp_path):
    result = _toy(tmp_path, "from toypkg import core\n")
    assert result.returncode != 0
    assert "BROKEN" in result.stdout


def test_clean_package_passes(tmp_path):
    result = _toy(tmp_path, "X = 2\n")
    assert result.returncode == 0, result.stdout


def test_repo_contracts_hold():
    result = subprocess.run([LINT_IMPORTS], cwd=REPO, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout
