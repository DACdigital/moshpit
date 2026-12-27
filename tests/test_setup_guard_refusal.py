"""Which computers setup is refused on. No kernel support needed: this runs everywhere."""

import sys

import pytest

from moshpit import setup_guard


@pytest.mark.parametrize("abi,machine,refused", [(6, "x86_64", False), (8, "aarch64", True), (5, "x86_64", True),
                                                 (-1, "x86_64", True)])
def test_an_old_kernel_or_another_processor_is_refused(abi, machine, refused):
    assert (setup_guard.refusal(abi, machine) is not None) is refused


def test_another_system_is_refused_before_any_kernel_call(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    assert setup_guard.refusal(8, "x86_64") is not None


def test_another_system_gets_no_kernel_call(monkeypatch):
    class Libc:
        def syscall(self, *args):
            raise AssertionError("a kernel call")

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(setup_guard, "_libc", Libc())
    assert setup_guard.refusal() is not None
