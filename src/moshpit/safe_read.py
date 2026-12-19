"""One safe way to read a text file that a person, an agent or another tool may have written.

`read_text_safe` returns the text, or raises `ReadError` (a ValueError) for a file that cannot be read: missing,
unreadable, a directory, not UTF-8 or over the size cap. The error text is the bare file name, the exception type and
a short reason. It never holds the absolute path or any of the content, because it reaches API replies, the audit
log and pushed events.

A missing file is the one case a caller may treat as normal: pass `default` to get it back instead of an error.
Everything else always raises, so a broken file is never taken for an empty one."""

from pathlib import Path
from typing import Any

_UNSET: Any = object()


class ReadError(ValueError):
    pass


class FileTooLarge(ReadError):
    """The file is over `max_bytes`."""


def _reason(e: Exception) -> str:
    name = type(e).__name__
    if isinstance(e, UnicodeDecodeError):
        return f"{name}: {e.reason}"
    if isinstance(e, OSError):
        return f"{name}: {e.strerror or 'cannot be read'}"
    return name


def open_safe(path: Any) -> Any:
    p = Path(path) if isinstance(path, str) else path
    return p.open("rb")


def read_bytes_safe(path: Any, *, default: Any = _UNSET, max_bytes: int | None = None) -> Any:
    p = Path(path) if isinstance(path, str) else path
    try:
        with p.open("rb") as f:
            return f.read(1 << 20) if max_bytes is None else f.read(max_bytes + 1)
    except FileNotFoundError:
        if default is not _UNSET:
            return default
        raise


def read_text_safe(path: Any, *, default: Any = _UNSET, max_bytes: int | None = None, errors: str = "strict") -> Any:
    """The text of `path` (a Path, a str or a package resource). `default` is returned only when the file is
    missing. `max_bytes` refuses a bigger file. `errors="replace"` turns bytes that are not UTF-8 into U+FFFD. Line ends are
    translated to "\n", as `Path.read_text` does."""
    p = Path(path) if isinstance(path, str) else path
    name = getattr(p, "name", "") or "file"
    try:
        with p.open("rb") as f:
            raw = f.read(1 << 20) if max_bytes is None else f.read(max_bytes + 1)
        if max_bytes is not None and len(raw) > max_bytes:
            raise FileTooLarge(f"{name} cannot be read: FileTooLarge: more than {max_bytes} bytes")
        return raw.decode("utf-8", errors=errors).replace("\r\n", "\n").replace("\r", "\n")
    except ReadError:
        raise
    except FileNotFoundError as e:
        if default is not _UNSET:
            return default
        raise ReadError(f"{name} cannot be read: {_reason(e)}") from None
    except (OSError, UnicodeDecodeError) as e:
        raise ReadError(f"{name} cannot be read: {_reason(e)}") from None
