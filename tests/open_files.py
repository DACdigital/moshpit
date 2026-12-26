"""A check that code leaves no file open. It looks at which descriptors are new, never at how many there are: something
left open earlier in the process can be closed at any moment (by the garbage collector, for one) and changes the count."""

import contextlib
import os
from collections.abc import Iterator


def open_files() -> dict[int, tuple[tuple[int, int], str]]:
    """Every open descriptor of this process: the identity of what it holds (device, inode) and a text for a message."""
    found = {}
    for name in os.listdir("/proc/self/fd"):
        with contextlib.suppress(OSError):  # closed since the listing: the listing's own descriptor, for one
            held = os.fstat(int(name))
            found[int(name)] = ((held.st_dev, held.st_ino), os.readlink(f"/proc/self/fd/{name}"))
    return found


@contextlib.contextmanager
def nothing_new_left_open() -> Iterator[None]:
    """Fail when a descriptor is open after the block that was not before it, or holds something else now. The text
    is not compared: it changes when the file is deleted."""
    before = {fd: identity for fd, (identity, _) in open_files().items()}
    yield
    left = [f"{fd} -> {text}" for fd, (identity, text) in sorted(open_files().items()) if before.get(fd) != identity]
    assert not left, f"left open: {', '.join(left)}"
