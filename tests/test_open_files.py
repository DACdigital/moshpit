"""The check for files left open: it fails on a new one, not on one that something else closed."""

import os

import pytest

from tests.open_files import nothing_new_left_open


@pytest.fixture
def two_files(tmp_path):
    for name in ("old", "new"):
        (tmp_path / name).write_text("")
    return tmp_path / "old", tmp_path / "new"


def test_a_file_from_before_that_is_closed_in_the_block_does_not_fail(two_files):
    old = os.open(two_files[0], os.O_RDONLY)
    with nothing_new_left_open():
        os.close(old)


def test_a_file_from_before_that_is_deleted_in_the_block_does_not_fail(two_files):
    old = os.open(two_files[0], os.O_RDONLY)
    with nothing_new_left_open():
        two_files[0].unlink()
    os.close(old)


def test_a_file_opened_and_closed_in_the_block_does_not_fail(two_files):
    with nothing_new_left_open():
        os.close(os.open(two_files[1], os.O_RDONLY))


def test_a_file_left_open_fails_and_is_named(two_files):
    left = []
    with pytest.raises(AssertionError) as e, nothing_new_left_open():
        left.append(os.open(two_files[1], os.O_RDONLY))
    os.close(left[0])
    assert f"{left[0]} -> {two_files[1]}" in str(e.value)


def test_a_leak_is_not_hidden_by_a_close(two_files):
    old = os.open(two_files[0], os.O_RDONLY)
    left = []
    with pytest.raises(AssertionError) as e, nothing_new_left_open():
        left.append(os.open(two_files[1], os.O_RDONLY))
        os.close(old)  # as many open as before
    os.close(left[0])
    assert str(two_files[1]) in str(e.value)


def test_a_number_that_points_somewhere_else_now_counts_as_new(two_files):
    number = os.open(two_files[0], os.O_RDONLY)
    with pytest.raises(AssertionError) as e, nothing_new_left_open():
        other = os.open(two_files[1], os.O_RDONLY)
        os.dup2(other, number)
        os.close(other)
    os.close(number)
    assert f"{number} -> {two_files[1]}" in str(e.value)
