"""Streaming reads of one Claude Code session file: the one entry point `read_lines`, line by line."""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any, BinaryIO

from moshpit.safe_read import ReadError, open_safe
from moshpit.sessions import SESSION_MAX_BYTES

REFUSAL = "cannot read this session file"  # the fixed error text: it never holds a path or any content
MAX_LINE_BYTES = 8 * 1024 * 1024  # a line longer than this is skipped: no single line is ever buffered whole


class SessionReadError(ValueError):
    """The file cannot be read: a symlink, not a regular file, over the cap (at open or during the read), or
    missing. The message is the fixed refusal text and holds no path."""


def read_lines(path: Path, max_bytes: int = SESSION_MAX_BYTES) -> Iterator[tuple[int, dict]]:
    """`(line_number, obj)` for every line of `path` that is a JSON object, 1-based physical line numbers.
    Skipped: blank lines, invalid JSON, invalid UTF-8, JSON that is not an object, a line nested too deep to
    parse, a line longer than MAX_LINE_BYTES, and the truncated last line (no newline). The file is streamed,
    never loaded whole and no single line is buffered beyond MAX_LINE_BYTES. A refusal raises
    SessionReadError."""
    return _iter_lines(_open(path, max_bytes))


def _open(path: Path, max_bytes: int) -> BinaryIO:
    """`open_safe` on the session file; every refusal becomes a SessionReadError with the fixed text."""
    try:
        return open_safe(path, max_bytes=max_bytes)
    except ReadError:
        raise SessionReadError(REFUSAL) from None


def _iter_lines(f: BinaryIO) -> Iterator[tuple[int, dict]]:
    """Decode and parse the lines of the open reader; the file is closed when the iteration ends or dies."""
    def bounded_readline() -> bytes:
        try:
            return f.readline(MAX_LINE_BYTES)
        except ReadError:
            raise SessionReadError(REFUSAL) from None  # over the cap mid-read: the same fixed refusal

    try:
        n = 0
        while True:
            raw = bounded_readline()
            if not raw:
                return
            n += 1
            if not raw.endswith(b"\n"):
                while True:  # a line of MAX_LINE_BYTES or more: drain the rest without accumulating it
                    nxt = bounded_readline()
                    if not nxt or nxt.endswith(b"\n"):
                        break
                continue  # too long to be a record; the line count stays correct
            try:
                text = raw.decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                continue  # bytes that are not UTF-8: the line is skipped
            try:
                obj: Any = json.loads(text)
            except (ValueError, RecursionError):
                continue  # not JSON, or nested too deep for the parser
            if isinstance(obj, dict):
                yield (n, obj)
    finally:
        f.close()