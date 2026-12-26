import pytest

from moshpit import probe_lines


def test_first():
    with pytest.raises(ValueError):
        probe_lines.first(-1)


def test_second():
    with pytest.raises(ValueError):
        probe_lines.second(10)
