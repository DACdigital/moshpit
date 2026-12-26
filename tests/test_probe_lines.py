import time

import pytest

from moshpit import probe_lines


def test_first():
    with pytest.raises(ValueError):
        probe_lines.first(-1)


def test_second():
    try:
        probe_lines.second(10)
    except ValueError:
        return
    time.sleep(110)  # noqa: TID251  probe: keeps the check busy, so that it can be cancelled midway
    pytest.fail("the guard is gone")
