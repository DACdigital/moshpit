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

What this does not do:
- O_NOFOLLOW covers the LAST part of the path only. A symlink in a parent folder is followed. The readers do not
  keep a path inside a folder: a caller that must do that checks it itself.
- `follow_symlinks=True` is for files the operator owns (config, token), which are often links. The target must
  still be a regular file and the cap still holds. Use it for no file an agent can write.
- The cap bounds bytes, not time. A regular file on a network or FUSE mount can stall the thread that reads it.

These readers block the thread that calls them for as long as the disk takes. Call them from a sync function, or
from async code through `asyncio.to_thread` or `run_in_threadpool`. scripts/check-safe-reads.sh enforces both.

A missing file is the one case a caller may treat as normal: pass `default` to get it back instead of an error.
Everything else always raises, so a broken file is never taken for an empty one."""

import contextlib
import errno
import functools
import io
import os
import secrets
import shutil
import stat
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any, BinaryIO

_UNSET: Any = object()

DEFAULT_MAX_BYTES = 32 * 1024 * 1024  # the cap when a caller gives none: far above any file moshpit reads
_COPY_CHUNK = 1024 * 1024  # what a write from a reader holds in memory at once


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


def _is_link(p: Any) -> bool:
    try:
        return stat.S_ISLNK(os.lstat(p).st_mode)
    except OSError:  # also a loop or an error in a parent folder
        return False


def open_safe(path: Any, *, max_bytes: int | None = None, follow_symlinks: bool = False) -> BinaryIO:
    """A blocking binary reader on a regular file. Refuses a symlink in the last part of the path (unless
    `follow_symlinks`), a FIFO, socket, device or directory, all before any read. Reading more than `max_bytes`
    (default DEFAULT_MAX_BYTES) raises FileTooLarge. A path that cannot be opened raises a ReadError; an error while
    reading (EIO and the like) is the OSError of the read: `read_bytes_safe` turns it into a ReadError."""
    p = Path(path) if isinstance(path, str) else path
    name, cap = _name(p), DEFAULT_MAX_BYTES if max_bytes is None else max_bytes
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOCTTY | (0 if follow_symlinks else os.O_NOFOLLOW)
    try:
        fd = os.open(p, flags)
    except FileNotFoundError as e:
        raise FileMissing(f"{name} cannot be read: {_reason(e)}") from None
    except OSError as e:
        if e.errno == errno.ENXIO or (e.errno == errno.ELOOP and not follow_symlinks and _is_link(p)):
            # a socket cannot be opened; or O_NOFOLLOW met a link. A loop in a parent folder is an ordinary error.
            raise NotARegularFile(f"{name} cannot be read: NotARegularFile: not a regular file") from None
        raise ReadError(f"{name} cannot be read: {_reason(e)}") from None
    return _reader_on(fd, name, cap)


def _reader_on(fd: int, name: str, cap: int) -> BinaryIO:
    """Check the open descriptor (regular file, within the cap), then wrap it. Closes `fd` on any refusal."""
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


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW


def _single(name: str) -> str:
    """`name` if it is one path component: a non-empty text with no slash and no NUL that is not `.` or `..`.
    Every `*_under` helper checks each folder part and the file name with this, before it opens or makes anything,
    so no name can leave the folder it is given. Anything else raises ReadError (the text holds no path)."""
    if not isinstance(name, str) or name in ("", ".", "..") or "/" in name or "\0" in name:
        raise ReadError("a name is not a single plain path component")
    return name


def _walk(root: Path | str, parts: Sequence[str], *, create: bool = False) -> int:
    """A descriptor on the folder `root/parts...`. `root` itself is the operator's (it may be reached through a
    link); every part below it is opened with O_NOFOLLOW|O_DIRECTORY relative to its parent descriptor, so a link
    anywhere below the root is refused, and no path is resolved a second time (no check-then-use gap).
    `create` makes missing folders. Raises ReadError; the text holds the name of the failing part only. Every part
    must be a single path component (checked before anything is opened or made)."""
    for part in parts:
        _single(part)
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError as e:
        raise ReadError(f"{_name(Path(root))} cannot be read: {_reason(e)}") from None
    for part in parts:
        try:
            if create:
                try:
                    os.mkdir(part, 0o755, dir_fd=fd)
                except FileExistsError:
                    pass
            nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
        except OSError as e:  # ELOOP: a link; ENOTDIR: a file or a link to one; ENOENT: missing
            os.close(fd)
            if isinstance(e, FileNotFoundError):  # a missing folder: nothing below it exists either
                raise FileMissing(f"{part} cannot be read: {_reason(e)}") from None
            raise ReadError(f"{part} cannot be read: {_reason(e)}") from None
        os.close(fd)
        fd = nxt
    return fd


def open_under(root: Path | str, parts: Sequence[str], name: str, *, max_bytes: int | None = None) -> tuple[BinaryIO, int]:
    """An open reader on the regular file `root/parts.../name` and its size, with no symlink below `root`: the
    descriptor that was checked is the one that is read. For a file an agent can place (see the module text on what
    O_NOFOLLOW does not cover). The caller closes it. Raises a ReadError that names the file only."""
    cap = DEFAULT_MAX_BYTES if max_bytes is None else max_bytes
    _single(name)
    dfd = _walk(root, parts)
    try:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOCTTY | os.O_NOFOLLOW, dir_fd=dfd)
        except FileNotFoundError as e:
            raise FileMissing(f"{name} cannot be read: {_reason(e)}") from None
        except OSError as e:
            if e.errno in (errno.ENXIO, errno.ELOOP):
                raise NotARegularFile(f"{name} cannot be read: NotARegularFile: not a regular file") from None
            raise ReadError(f"{name} cannot be read: {_reason(e)}") from None
    finally:
        os.close(dfd)
    f = _reader_on(fd, name, cap)
    return f, os.fstat(f.fileno()).st_size


def read_bytes_under(root: Path | str, parts: Sequence[str], name: str, *, max_bytes: int | None = None) -> bytes:
    """The bytes of the regular file `root/parts.../name`, opened with `open_under`. Raises a ReadError that names the
    file only."""
    f, _ = open_under(root, parts, name, max_bytes=max_bytes)
    try:
        with f:
            return f.read()
    except ReadError:
        raise
    except OSError as e:
        raise ReadError(f"{name} cannot be read: {_reason(e)}") from None


def plain_files_under(root: Path | str, parts: Sequence[str]) -> list[str]:
    """The names of the regular files directly in `root/parts...`. A link, a FIFO, a device and a folder are left
    out; no link below `root` is followed. The names are a snapshot: read each one with `read_bytes_under`, which
    checks it again. Raises ReadError (the name of the failing part only)."""
    dfd = _walk(root, parts)
    try:
        with os.scandir(dfd) as it:
            return sorted(e.name for e in it if e.is_file(follow_symlinks=False))
    except OSError as e:
        raise ReadError(f"{parts[-1] if parts else 'folder'} cannot be listed: {_reason(e)}") from None
    finally:
        os.close(dfd)


def write_bytes_under(root: Path | str, parts: Sequence[str], name: str, data: bytes | BinaryIO) -> None:
    """Write `data` (bytes, or an open binary reader that is copied a chunk at a time, so a big file is never held
    in memory; an error of its read is raised as it is) as `root/parts.../name`, making missing folders.
    No link below `root` is followed: the bytes go to a new file (O_CREAT|O_EXCL|O_NOFOLLOW, random name) in the
    folder descriptor of the walk, and `renameat` puts it over `name`. Whatever stood at `name` (a link, a FIFO, a
    file with other hard links) is replaced as a name and never written through; a folder at `name` is an error.
    A failed write leaves no temp file.
    A link or a non-folder in the folder chain raises ReadError; a failure of the write itself (a folder at `name`,
    permission, disk full) is the OSError, as with `write_text`. `name` and every part must be a single path
    component, else ReadError before anything is made."""
    _single(name)  # the parts are checked by _walk before it makes a folder
    if hasattr(data, "read"):
        chunks: Iterator[Any] = iter(functools.partial(data.read, _COPY_CHUNK), b"")
    else:  # data that is no buffer (a str) is a TypeError here, before any folder or file is made
        chunks = iter((memoryview(data),))
    dfd = _walk(root, parts, create=True)
    tmp = f".{secrets.token_hex(8)}.tmp"  # without `name`: any name the file system takes can be written
    try:
        # O_EXCL and O_NOFOLLOW are defence in depth: the name is random and made in a folder we hold open, so
        # nothing can already stand there; they only matter if that ever stops being true.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOCTTY | os.O_NOFOLLOW,
                     0o644, dir_fd=dfd)
        try:
            try:
                for chunk in chunks:
                    view = memoryview(chunk)
                    while view:
                        view = view[os.write(fd, view):]
            finally:
                os.close(fd)
            os.rename(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
        except BaseException:  # not only OSError: an interrupt must not leave the temp file either
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=dfd)
            raise
    finally:
        os.close(dfd)


def write_new_under(root: Path | str, parts: Sequence[str], name: str, data: bytes) -> None:
    """Create `root/parts.../name` with `data`, only if nothing stands at `name`, making missing folders. For a
    file that must not replace another (an upload): the create is one step (O_CREAT|O_EXCL|O_NOFOLLOW) in the
    folder descriptor of the walk, so two writers cannot both win and a link at `name` is never followed.
    Raises FileExistsError when anything (a file, a link, a FIFO, a folder) is at `name`. A link or a non-folder in
    the folder chain raises ReadError (`root` is the operator's and may be a link). Any other write failure is the
    raw OSError, as with `write_bytes_under`; a failed write removes the file it made. `name` and every part must be
    a single path component, else ReadError before anything is made. Unlike `write_bytes_under` the bytes are written
    in place, so a reader can see a half-written file while the write runs."""
    _single(name)  # the parts are checked by _walk before it makes a folder
    view = memoryview(data)  # data that is no buffer (a str) is a TypeError here, before any folder or file is made
    dfd = _walk(root, parts, create=True)
    try:
        # O_NOFOLLOW is defence in depth: O_CREAT|O_EXCL never follows a link (a link at the name is EEXIST); it
        # only matters if that ever stops being true.
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOCTTY | os.O_NOFOLLOW,
                     0o644, dir_fd=dfd)
        try:
            try:
                while view:
                    view = view[os.write(fd, view):]
            finally:
                os.close(fd)
        except BaseException:  # not only OSError: an interrupt must not leave a half-written file under the name
            with contextlib.suppress(OSError):
                os.unlink(name, dir_fd=dfd)  # the file is ours: O_EXCL made it
            raise
    finally:
        os.close(dfd)


def copyfile_under(src_root: Path | str, src_parts: Sequence[str], src_name: str,
                   dst_root: Path | str, dst_parts: Sequence[str], dst_name: str,
                   max_bytes: int | None = None) -> None:
    """Copy the regular file `src_root/src_parts.../src_name` to `dst_root/dst_parts.../dst_name`, following no link
    below either root. The source is read with `read_bytes_under` (a ReadError for a link, a FIFO, a folder, a
    missing file, or more than `max_bytes`, default DEFAULT_MAX_BYTES) and the copy is written with
    `write_bytes_under` (replaces whatever name is at the destination; a failed write is the raw OSError). All
    names are checked before the source is read. Both roots are the operator's and may be links."""
    for part in (*src_parts, src_name, *dst_parts, dst_name):
        _single(part)
    data = read_bytes_under(src_root, src_parts, src_name, max_bytes=max_bytes)
    write_bytes_under(dst_root, dst_parts, dst_name, data)


def unlink_under(root: Path | str, parts: Sequence[str], name: str) -> None:
    """Remove the name `root/parts.../name` (a link is removed, never followed). A missing name is fine."""
    _single(name)
    dfd = _walk(root, parts)
    try:
        try:
            os.unlink(name, dir_fd=dfd)
        except FileNotFoundError:
            pass
        except OSError as e:
            raise ReadError(f"{name} cannot be removed: {_reason(e)}") from None
    finally:
        os.close(dfd)


def rename_under(root: Path | str, parts: Sequence[str], name: str, to_parts: Sequence[str]) -> None:
    """Move `root/parts.../name` into the folder `root/to_parts...`, under the same name, through descriptors of both
    folders: no link below `root` is followed. A link or a missing folder raises ReadError; a failed rename is the
    OSError."""
    _single(name)
    src = _walk(root, parts)
    try:
        dst = _walk(root, to_parts)
        try:
            os.rename(name, name, src_dir_fd=src, dst_dir_fd=dst)
        finally:
            os.close(dst)
    finally:
        os.close(src)


def make_dirs_under(root: Path | str, parts: Sequence[str]) -> None:
    """Make the folder `root/parts...` and what is missing on the way to it. A folder that is there is fine; a link or
    a file anywhere below `root` raises ReadError (the name of the failing part only), and nothing is made behind it."""
    os.close(_walk(root, parts, create=True))


def rmtree_under(root: Path | str, parts: Sequence[str], name: str) -> None:
    """Remove the folder `root/parts.../name` and all in it, as far as that works: what cannot be removed stays, and
    a missing folder is fine. No link is followed: one in the folder chain raises ReadError, one at `name` stays, and
    one inside the folder is removed as a name."""
    _single(name)
    dfd = _walk(root, parts)
    try:
        shutil.rmtree(name, ignore_errors=True, dir_fd=dfd)
        if hasattr(os, "O_PATH"):  # Linux, where commands run that may leave folders without rights
            with contextlib.suppress(OSError, RecursionError):
                _open_up(name, dfd)
                shutil.rmtree(name, ignore_errors=True, dir_fd=dfd)
    finally:
        os.close(dfd)


def _open_up(name: str, dfd: int) -> None:
    """Give the owner all rights on the folder `name` under `dfd` and on every folder below it. No link is followed:
    each folder is held by a descriptor before its rights are changed."""
    held = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=dfd)  # fails for a link and a file
    try:
        os.chmod(f"/proc/self/fd/{held}", stat.S_IRWXU)
        fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=held)
    finally:
        os.close(held)
    try:
        with os.scandir(fd) as entries:
            below = [e.name for e in entries if e.is_dir(follow_symlinks=False)]
        for sub in below:
            with contextlib.suppress(OSError):
                _open_up(sub, fd)
    finally:
        os.close(fd)


def read_bytes_safe(path: Any, *, default: Any = _UNSET, max_bytes: int | None = None,
                    follow_symlinks: bool = False) -> Any:
    """The bytes of `path`. `default` is returned only when the file is missing. Over `max_bytes` is an error.
    `follow_symlinks` is for files the operator owns only (see the module text)."""
    p = Path(path) if isinstance(path, str) else path
    name = _name(p)
    try:
        if not isinstance(p, os.PathLike):  # a package resource that is not a path: nothing an agent can write
            cap = DEFAULT_MAX_BYTES if max_bytes is None else max_bytes
            try:
                with p.open("rb") as f:
                    raw = f.read(cap + 1)
            except FileNotFoundError as e:
                raise FileMissing(f"{name} cannot be read: {_reason(e)}") from None
            if len(raw) > cap:
                raise FileTooLarge(f"{name} cannot be read: FileTooLarge: more than {cap} bytes")
            return raw
        with open_safe(p, max_bytes=max_bytes, follow_symlinks=follow_symlinks) as f:
            return f.read()
    except FileMissing:
        if default is not _UNSET:
            return default
        raise
    except ReadError:
        raise
    except OSError as e:  # an error of the read itself (EIO and the like), or of a resource
        raise ReadError(f"{name} cannot be read: {_reason(e)}") from None


def read_text_safe(path: Any, *, default: Any = _UNSET, max_bytes: int | None = None, errors: str = "strict",
                   follow_symlinks: bool = False) -> Any:
    """The text of `path` (a Path, a str or a package resource). `default` is returned only when the file is
    missing. `max_bytes` refuses a bigger file. `errors="replace"` turns bytes that are not UTF-8 into U+FFFD. Line ends are
    translated to "\n", as `Path.read_text` does. `follow_symlinks` is for files the operator owns only."""
    p = Path(path) if isinstance(path, str) else path
    try:
        raw = read_bytes_safe(p, max_bytes=max_bytes, follow_symlinks=follow_symlinks)
        return raw.decode("utf-8", errors=errors).replace("\r\n", "\n").replace("\r", "\n")
    except FileMissing:
        if default is not _UNSET:
            return default
        raise
    except UnicodeDecodeError as e:
        raise ReadError(f"{_name(p)} cannot be read: {_reason(e)}") from None
    except OSError as e:
        raise ReadError(f"{_name(p)} cannot be read: {_reason(e)}") from None
