import pytest

from moshpit import probe_numbers


def test_half_refuses_an_odd_number():
    with pytest.raises(ValueError):
        probe_numbers.half(3)


def test_first_of_nothing_is_zero():
    assert probe_numbers.first([]) == 0


def test_shorten_keeps_eight_letters():
    assert probe_numbers.shorten("abcdefghij") == "abcdefgh"
