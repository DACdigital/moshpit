"""Which computers setup is refused on. No kernel support needed: this runs everywhere."""

import pytest

from moshpit import setup_guard


@pytest.mark.parametrize("abi,machine,refused", [(6, "x86_64", False), (8, "aarch64", True), (5, "x86_64", True),
                                                 (-1, "x86_64", True)])
def test_an_old_kernel_or_another_processor_is_refused(abi, machine, refused):
    assert (setup_guard.refusal(abi, machine) is not None) is refused
