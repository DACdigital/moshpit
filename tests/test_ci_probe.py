"""Temporary, reverted afterwards: the test of the probe guard."""

import pytest

from moshpit.privacy import ci_probe


def test_ci_probe_refuses_a_long_text():
    assert ci_probe("short") == "short"
    with pytest.raises(ValueError):
        ci_probe("x" * 9)
