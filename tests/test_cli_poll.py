"""The meter poll interval from the environment: only a positive finite number is used, everything else is 300."""

import pytest

from moshpit import cli


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(None, 300.0, id="unset"),
        pytest.param("60", 60.0, id="sixty"),
        pytest.param("abc", 300.0, id="not-a-number"),
        pytest.param("0", 300.0, id="zero"),
        pytest.param("-5", 300.0, id="negative"),
        pytest.param("nan", 300.0, id="nan"),
        pytest.param("inf", 300.0, id="inf"),
        pytest.param("1e999", 300.0, id="overflow-to-inf"),
    ],
)
def test_meter_poll_s_uses_only_a_positive_finite_number(monkeypatch, raw, expected):
    """One table for MOSHPIT_METER_POLL_S: unset, unreadable, zero, negative or not finite all give the default."""
    if raw is None:
        monkeypatch.delenv("MOSHPIT_METER_POLL_S", raising=False)
    else:
        monkeypatch.setenv("MOSHPIT_METER_POLL_S", raw)
    assert cli._env_poll_s() == expected