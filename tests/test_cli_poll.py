"""Time settings from the environment: only a finite number in range is used, everything else is the default."""

import pytest

from moshpit import cli
from moshpit.runs import manager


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


@pytest.mark.parametrize(("name", "read", "default"), [
    pytest.param("MOSHPIT_METER_STALE_S", manager._env_stale_s, 900.0, id="stale"),
    pytest.param("MOSHPIT_DONE_GRACE", manager._env_done_grace, 120.0, id="done-grace"),
])
@pytest.mark.parametrize(("raw", "expected"), [
    pytest.param(None, None, id="unset"),
    pytest.param("60", 60.0, id="sixty"),
    pytest.param("0", 0.0, id="zero"),
    pytest.param("abc", None, id="not-a-number"),
    pytest.param("-5", None, id="negative"),
    pytest.param("nan", None, id="nan"),
    pytest.param("inf", None, id="inf"),
    pytest.param("1e999", None, id="overflow-to-inf"),
])
def test_a_time_limit_uses_only_a_finite_number_from_zero(monkeypatch, name, read, default, raw, expected):
    if raw is None:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, raw)
    assert read() == (default if expected is None else expected)
