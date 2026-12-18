"""The once-per-project load warning must not leak from one test into the next."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_the_load_warning_dedup_does_not_leak_between_tests():
    # The first file logs the "project definition could not be loaded" warning for project "demo"; the second
    # expects to see the same warning logged. Fixed order, so the result does not depend on a random seed.
    order = ["tests/test_lead_limit_warning_extra.py", "tests/test_lead_limit_warning.py"]
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:randomly", "-p", "no:cacheprovider", "-q", *order],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert done.returncode == 0, done.stdout[-1500:]
