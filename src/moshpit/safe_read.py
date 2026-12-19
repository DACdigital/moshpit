"""One safe way to read a file that a person, an agent or another tool may have written.

`read_text_safe` returns the text, or raises `ReadError` (a ValueError) for a file that cannot be read: missing,
unreadable, a directory, a symlink, a FIFO, a socket or a device, not UTF-8 or over the size cap. The error text is
the bare file name, the exception type and a short reason. It never holds the absolute path or any of the content,
because it reaches API replies, the audit log and pushed events.

An agent may replace a file with a FIFO, a device node or a socket. A plain open() on a FIFO blocks for ever, and a
read of /dev/zero never ends. So every reader here opens with O_NONBLOCK|O_NOFOLLOW, checks the open descriptor with
fstat and refuses anything that is not a regular file BEFORE the first read, then switches to blocking mode. Every
read is also capped (`max_bytes`, default `DEFAULT_MAX_BYTES`): at most cap+1 bytes are taken, and a longer file is
refused. Both limits hold on their own, so a read is never unbounded even if one check were bypassed.

These readers block the thread that calls them for as long as the disk takes. Call them from a sync function, or
from async code through `asyncio.to_thread` or `run_in_threadpool`. scripts/check-safe-reads.sh enforces both.

A missing file is the one case a caller may treat as normal: pass `default` to get it back instead of an error.
Everything else always raises, so a broken file is never taken for an empty one."""

import errno
import io
import os
import stat
from pathlib import Path
from typing import Any, BinaryIO

_UNSET: Any = object()

DEFAULT_MAX_BYTES = 32 * 1024 * 1024  # the cap when a caller gives none: far above any file moshpit reads


class ReadError(ValueError):
    pass


class FileTooLarge(ReadError):
    """The file is over `max_bytes`."""


class FileMissing(ReadError):
    """The file does not exist (the only case `default` covers)."""


class NotARegularFile(ReadError):
    """A FIFO, a socket, a device or a symlink where a file was expected."""


def _reason(e: Exception) -> str:
    name = type(e).__name__
    if isinstance(e, UnicodeDecodeError):
        return f"{name}: {e.reason}"
    if isinstance(e, OSError):
        return f"{name}: {e.strerror or 'cannot be read'}"
    return name


def _name(p: Any) -> str:
    return getattr(p, "name", "") or "file"


class _CappedRaw(io.RawIOBase):
    """Reads from a descriptor and raises FileTooLarge when more than `cap` bytes have come out of it."""

    def __init__(self, fd: int, cap: int, name: str):
        super().__init__()
        self._fd, self._cap, self._name, self._n = fd, cap, name, 0

    def readable(self) -> bool:
        return True

    def fileno(self) -> int:
        return self._fd

    def readinto(self, b: Any) -> int:
        want = min(len(b), self._cap + 1 - self._n)  # never ask the kernel for more than cap+1 bytes in all
        chunk = os.read(self._fd, want) if want > 0 else b""
        self._n += len(chunk)
        if self._n > self._cap:
            raise FileTooLarge(f"{self._name} cannot be read: FileTooLarge: more than {self._cap} bytes")
        b[:len(chunk)] = chunk
        return len(chunk)

    def close(self) -> None:
        if not self.closed:
            try:
                os.close(self._fd)
            finally:
                super().close()


def open_safe(path: Any, *, max_bytes: int | None = None) -> BinaryIO:
    """A blocking binary reader on a regular file. Refuses a symlink, FIFO, socket, device or directory before any
    read. Reading more than `max_bytes` (default DEFAULT_MAX_BYTES) raises FileTooLarge. Raises ReadError only."""
    p = Path(path) if isinstance(path, str) else path
    name, cap = _name(p), DEFAULT_MAX_BYTES if max_bytes is None else max_bytes
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NOCTTY)
    except FileNotFoundError as e:
        raise FileMissing(f"{name} cannot be read: {_reason(e)}") from None
    except OSError as e:
        if e.errno == errno.ELOOP:  # O_NOFOLLOW on a symlink
            raise NotARegularFile(f"{name} cannot be read: NotARegularFile: not a regular file") from None
        raise ReadError(f"{name} cannot be read: {_reason(e)}") from None
    try:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            raise ReadError(f"{name} cannot be read: {_reason(IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR)))}")
        if not stat.S_ISREG(st.st_mode):
            raise NotARegularFile(f"{name} cannot be read: NotARegularFile: not a regular file")
        if st.st_size > cap:
            raise FileTooLarge(f"{name} cannot be read: FileTooLarge: more than {cap} bytes")
        os.set_blocking(fd, True)  # regular file: from here on it is a plain blocking read
        return io.BufferedReader(_CappedRaw(fd, cap, name))
    except BaseException:
        os.close(fd)
        raise


def read_bytes_safe(path: Any, *, default: Any = _UNSET, max_bytes: int | None = None) -> Any:
    """The bytes of `path`. `default` is returned only when the file is missing. Over `max_bytes` is an error."""
    p = Path(path) if isinstance(path, str) else path
    if not isinstance(p, os.PathLike):  # a package resource: not a place an agent can write
        cap = DEFAULT_MAX_BYTES if max_bytes is None else max_bytes
        with p.open("rb") as f:
            raw = f.read(cap + 1)
        if len(raw) > cap:
            raise FileTooLarge(f"{_name(p)} cannot be read: FileTooLarge: more than {cap} bytes")
        return raw
    try:
        with open_safe(p, max_bytes=max_bytes) as f:
            return f.read()
    except FileMissing:
        if default is not _UNSET:
            return default
        raise
    except ReadError:
        raise
    except OSError as e:  # a read error after the open (EIO and the like)
        raise ReadError(f"{_name(p)} cannot be read: {_reason(e)}") from None


def read_text_safe(path: Any, *, default: Any = _UNSET, max_bytes: int | None = None, errors: str = "strict") -> Any:
    """The text of `path` (a Path, a str or a package resource). `default` is returned only when the file is
    missing. `max_bytes` refuses a bigger file. `errors="replace"` turns bytes that are not UTF-8 into U+FFFD. Line ends are
    translated to "\n", as `Path.read_text` does."""
    p = Path(path) if isinstance(path, str) else path
    try:
        raw = read_bytes_safe(p, max_bytes=max_bytes)
        return raw.decode("utf-8", errors=errors).replace("\r\n", "\n").replace("\r", "\n")
    except FileMissing:
        if default is not _UNSET:
            return default
        raise
    except FileNotFoundError as e:  # a package resource that is missing
        if default is not _UNSET:
            return default
        raise ReadError(f"{_name(p)} cannot be read: {_reason(e)}") from None
    except UnicodeDecodeError as e:
        raise ReadError(f"{_name(p)} cannot be read: {_reason(e)}") from None
    except OSError as e:
        raise ReadError(f"{_name(p)} cannot be read: {_reason(e)}") from None
