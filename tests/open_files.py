"""A check that code leaves no file open. It looks at which descriptors are new, never at how many there are: something
left open earlier in the process can be closed at any moment (by the garbage collector, for one) and changes the count."""

import contextlib
import os
from collections.abc import Iterator


def open_files() -> dict[int, str]:
    """Every open descriptor of this process, with what it points to."""
    found = {}
    for name in os.listdir("/proc/self/fd"):
        with contextlib.suppress(FileNotFoundError):  # the descriptor of this listing
            found[int(name)] = os.readlink(f"/proc/self/fd/{name}")
    return found


@contextlib.contextmanager
def nothing_new_left_open() -> Iterator[None]:
    """Fail when a descriptor is open after the block that was not before it, or points somewhere else now."""
    before = open_files()
    yield
    left = [f"{fd} -> {target}" for fd, target in sorted(open_files().items()) if before.get(fd) != target]
    assert not left, f"left open: {', '.join(left)}"
